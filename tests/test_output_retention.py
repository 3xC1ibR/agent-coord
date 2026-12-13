from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "agent-coord" / "scripts"))

from agent_coord import output_retention
from agent_coord import transcript_store as transcripts_module
from agent_coord.output_retention import (HEAD_CHARACTERS, RETAINED_CHARACTERS, RETENTION_FIELD, TAIL_CHARACTERS,
                                          OutputAccumulator, OutputFile, bounded_display, omission_notice,
                                          published_path, retain_item)
from agent_coord.codex_app_server import BrowserSessions
from agent_coord.history_persistence import read_history
from agent_coord.history_window import recent_view
from agent_coord.store import CoordinationStore
from agent_coord.transcript_store import JournalBusy, _journal_file_frames

from test_codex_app_server import FakeCodex

# Wide characters keep CPython strings at four bytes per character, as in the incident.
UNICODE_LINE = "rg: 日本語のテキスト — résumé ✓ 🙂 voice-dispatch\n"


def published(path, text):
    """Where an output with exactly ``text`` is published (outputs are addressed by content)."""
    return published_path(path, hashlib.sha256(text.encode("utf-8")).hexdigest())


def unicode_deltas(total_characters: int, delta_characters: int = 4096):
    text = UNICODE_LINE * (delta_characters // len(UNICODE_LINE) + 1)
    sent = 0
    while sent < total_characters:
        piece = text[: min(delta_characters, total_characters - sent)]
        sent += len(piece)
        yield piece


def open_descriptor_paths():
    """Paths of the files this process holds open, as the operating system reports them."""
    paths = []
    for name in os.listdir("/dev/fd"):
        try:
            if sys.platform == "darwin":
                paths.append(fcntl.fcntl(int(name), fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0").decode())
            else:
                paths.append(os.readlink("/proc/self/fd/" + name))
        except (OSError, ValueError):
            continue  # Closed since the listing, or not a file with a path.
    return paths


class OutputAccumulatorTests(unittest.TestCase):
    def test_short_output_is_kept_exactly_and_rendered_on_each_delta(self):
        accumulator = OutputAccumulator()
        for piece in ("one ", "two ", "three"):
            accumulator.append(piece)
            self.assertTrue(accumulator.due())
        self.assertEqual(accumulator.render(), ("one two three", None))

    def test_long_output_keeps_head_and_tail_with_exact_counts(self):
        text = "".join(f"{index:08d}\n" for index in range(40_000))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        writer = OutputFile(Path(directory.name) / "output.txt")
        accumulator = OutputAccumulator(lambda: writer)
        for start in range(0, len(text), 1000):
            accumulator.append(text[start:start + 1000])
        display, record = accumulator.render()
        omitted = len(text) - HEAD_CHARACTERS - TAIL_CHARACTERS
        self.assertEqual(display, text[:HEAD_CHARACTERS] + omission_notice(omitted) + text[-TAIL_CHARACTERS:])
        self.assertEqual(record.pop("outputRevision"), accumulator.revision)
        self.assertEqual(record.pop("receivedSha256"), hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(record, {"characters": len(text), "headCharacters": HEAD_CHARACTERS,
                                  "tailCharacters": TAIL_CHARACTERS, "omittedCharacters": omitted})
        self.assertEqual((display, record), bounded_display(text))
        self.assertTrue(accumulator.matches(text))
        self.assertFalse(accumulator.matches(text[:-1] + "x"))
        middle = len(text) // 2
        self.assertFalse(accumulator.matches(text[:middle] + "x" + text[middle + 1:]), "identity is exact")
        accumulator.abandon()
        self.assertFalse(OutputAccumulator().matches(text), "without a file nothing can be reused")

    def test_single_delta_larger_than_the_display_is_bounded(self):
        accumulator = OutputAccumulator()
        accumulator.append("a" * 10)
        accumulator.append("b" * (RETAINED_CHARACTERS * 4))
        display, record = accumulator.render()
        self.assertEqual(len(display), HEAD_CHARACTERS + TAIL_CHARACTERS + len(omission_notice(record["omittedCharacters"])))
        self.assertTrue(display.startswith("a" * 10 + "b"))
        self.assertTrue(display.endswith("b" * TAIL_CHARACTERS))
        self.assertEqual(record["characters"], 10 + RETAINED_CHARACTERS * 4)

    def test_rendering_work_is_linear_in_received_characters(self):
        # Copying is counted, not timed: rebuilds happen at most once per
        # RENDER_INTERVAL characters and each copies a bounded display.
        for delta_characters in (1, 64, 4096):
            with self.subTest(delta_characters=delta_characters):
                accumulator = OutputAccumulator()
                copied = received = 0
                total = 400_000 if delta_characters > 1 else 120_000
                for piece in unicode_deltas(total, delta_characters):
                    accumulator.append(piece)
                    received += len(piece)
                    if accumulator.due():
                        copied += len(accumulator.render()[0])
                self.assertEqual(received, total)
                self.assertLessEqual(copied, 10 * received + output_retention.RENDER_INTERVAL ** 2)

    def test_complete_output_is_written_once_in_order(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "outputs" / "item.txt"
            accumulator = OutputAccumulator(lambda: OutputFile(path))
            pieces = list(unicode_deltas(300_000, 3000))
            for piece in pieces:
                accumulator.append(piece)
            self.assertFalse(path.exists())
            stored = accumulator.finish()
            complete = "".join(pieces)
            self.assertEqual(published(path, complete).read_text(encoding="utf-8"), complete)
            self.assertEqual(stored, (len(complete.encode("utf-8")), hashlib.sha256(complete.encode("utf-8")).hexdigest()))
            self.assertEqual(list(path.parent.glob("*.partial")), [])

    def test_checkpointed_output_continues_in_another_accumulator(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "outputs" / "item.txt"
            first = OutputAccumulator(lambda: OutputFile(path, inline_flush=False))
            before = "".join(unicode_deltas(150_000))
            first.append(before)
            fields = first.checkpoint()
            self.assertEqual(published(path, before).read_text(encoding="utf-8"), before)
            display, record = first.render()
            self.assertEqual(record["checkpointCharacters"], len(before))
            first.abandon()
            self.assertEqual(published(path, before).read_text(encoding="utf-8"), before,
                             "a handover leaves the checkpoint")
            # The next runtime resumes from the saved display and record.
            second = OutputAccumulator.resume(display, record, lambda: OutputFile(path, inline_flush=False))
            second.append("after ✓")
            self.assertTrue(second.matches(before + "after ✓"))
            size, digest = second.finish()
            complete = (before + "after ✓").encode("utf-8")
            self.assertEqual(published(path, before + "after ✓").read_bytes(), complete)
            self.assertEqual((size, digest), (len(complete), hashlib.sha256(complete).hexdigest()))
            self.assertEqual(fields["checkpointBytes"], len(before.encode("utf-8")))

    def test_continuation_refuses_a_changed_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "outputs" / "item.txt"
            first = OutputAccumulator(lambda: OutputFile(path))
            first.append("x" * 100_000)
            first.checkpoint()
            display, record = first.render()
            first.abandon()
            checkpoint = published(path, "x" * 100_000)
            checkpoint.write_text("y" * 100_000, encoding="utf-8")
            second = OutputAccumulator.resume(display, record, lambda: OutputFile(path))
            second.append("z")
            with self.assertRaises(OSError):
                second.finish()
            self.assertEqual(checkpoint.read_text(encoding="utf-8"), "y" * 100_000)

    def test_failed_inline_write_never_raises_to_the_streaming_caller(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        writer = OutputFile(Path(directory.name) / "output.txt")
        with patch.object(output_retention.os, "write", side_effect=OSError("disk full")):
            writer.write("x" * (output_retention.INLINE_FLUSH_BYTES + 1))
        writer.write("more")
        self.assertIsNone(writer.digest())
        with self.assertRaises(OSError):
            writer.finish()
        self.assertEqual(list(Path(directory.name).iterdir()), [])

    def test_resumed_shortened_display_continues_without_claiming_a_complete_file(self):
        text = "x" * 200_000
        display, record = bounded_display(text)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "item.txt"
            accumulator = OutputAccumulator.resume(display, record, lambda: OutputFile(path))
            accumulator.append("tail-end")
            resumed, resumed_record = accumulator.render()
            self.assertTrue(resumed.endswith("tail-end"))
            self.assertTrue(resumed.startswith("x" * HEAD_CHARACTERS))
            self.assertEqual(resumed_record["characters"], 200_008)
            self.assertIsNone(accumulator.finish())
            self.assertFalse(path.exists())
            self.assertEqual(list(Path(directory).glob("*.partial")), [])

    def test_retain_item_reuses_a_matching_streamed_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "item.txt"
            accumulator = OutputAccumulator(lambda: OutputFile(path))
            pieces = list(unicode_deltas(200_000))
            for piece in pieces:
                accumulator.append(piece)
            complete = "".join(pieces)
            written = []
            item = {"id": "exec", "type": "commandExecution", "aggregatedOutput": complete}
            retained = retain_item(item, lambda item_id, text: written.append(item_id), accumulator)
            self.assertEqual(written, [])
            self.assertIs(item["aggregatedOutput"], complete)
            self.assertEqual(retained[RETENTION_FIELD]["storedBytes"], len(complete.encode("utf-8")))
            self.assertEqual(published(path, complete).read_text(encoding="utf-8"), complete)


class StreamedCommandOutputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "coord.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.thread_id = self.sessions.create({"name": "Search"})["session"]["thread_id"]
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=self.thread_id))
        self.turn_id = self.sessions.send(self.thread_id, {"message": "Search everything"})["turn"]["id"]
        self.params = {"threadId": self.thread_id, "turnId": self.turn_id}

    def stream(self, total_characters: int, item_id: str = "exec-search", *, keep: bool = True):
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": item_id, "type": "commandExecution", "command": "rg voice-dispatch /", "aggregatedOutput": None,
            "status": "inProgress"}}})
        pieces = []
        for piece in unicode_deltas(total_characters):
            if keep:
                pieces.append(piece)
            self.sessions._event({"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": item_id, "delta": piece}})
        return "".join(pieces)

    def item(self, item_id: str = "exec-search"):
        with self.sessions.lock:
            self.sessions._render_outputs_locked(self.thread_id)
            turn = self.sessions.histories[self.thread_id]["turns"][-1]
            return next(item for item in turn["items"] if item["id"] == item_id)

    def assert_bounded(self, item, characters):
        display = item["aggregatedOutput"]
        record = item[RETENTION_FIELD]
        self.assertEqual(record["characters"], characters)
        self.assertEqual(record["omittedCharacters"], characters - HEAD_CHARACTERS - TAIL_CHARACTERS)
        self.assertEqual(len(display), HEAD_CHARACTERS + TAIL_CHARACTERS + len(omission_notice(record["omittedCharacters"])))

    def test_streamed_output_is_bounded_in_memory_history_views_and_saved_rows(self):
        complete = self.stream(3_000_000)
        live = self.item()
        self.assert_bounded(live, len(complete))
        self.assertEqual(live["aggregatedOutput"][:HEAD_CHARACTERS], complete[:HEAD_CHARACTERS])
        self.assertEqual(live["aggregatedOutput"][-TAIL_CHARACTERS:], complete[-TAIL_CHARACTERS:])
        snapshot = self.sessions.history_snapshot(self.thread_id)
        self.assertLess(len(json.dumps(snapshot)), 4 * RETAINED_CHARACTERS)
        view = recent_view(snapshot, live_turn=self.turn_id)
        self.assertLess(len(json.dumps(view)), 4 * RETAINED_CHARACTERS)

        completed = {"id": "exec-search", "type": "commandExecution", "command": "rg voice-dispatch /",
                     "aggregatedOutput": complete, "exitCode": 0, "status": "completed"}
        published = []
        original_publish = self.sessions._publish
        with patch.object(self.sessions, "_publish", side_effect=lambda method, params, **extra: (
                published.append((method, params)), original_publish(method, params, **extra))):
            self.sessions._event({"method": "item/completed", "params": {**self.params, "item": completed}})
        self.assertIs(completed["aggregatedOutput"], complete)
        completion = next(params for method, params in published if method == "item/completed")
        self.assert_bounded(completion["item"], len(complete))
        self.sessions._event({"method": "turn/completed", "params": {
            "threadId": self.thread_id, "turn": {"id": self.turn_id, "status": "completed", "items": []}}})
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))

        final = self.item()
        self.assert_bounded(final, len(complete))
        stored = self.sessions.output_file(self.thread_id, self.turn_id, "exec-search")
        self.assertEqual(stored.read_text(encoding="utf-8"), complete)
        self.assertEqual(final[RETENTION_FIELD]["storedBytes"], stored.stat().st_size)
        directory = self.store.transcripts.directory_for(self.thread_id)
        self.assertLess((directory / "turns.full.jsonl").stat().st_size, 40 * RETAINED_CHARACTERS)
        self.assertLess((directory / "turns.compact.jsonl").stat().st_size, 40 * RETAINED_CHARACTERS)
        full_turn = self.store.transcripts.read_turn_full(self.thread_id, self.turn_id)
        saved = next(item for item in full_turn["items"] if item["id"] == "exec-search")
        self.assertEqual(saved[RETENTION_FIELD]["storedBytes"], stored.stat().st_size)
        self.assert_bounded(saved, len(complete))
        persisted = read_history(self.store, self.thread_id)
        self.assert_bounded(next(item for item in persisted["turns"][-1]["items"] if item["id"] == "exec-search"),
                            len(complete))

    def test_output_without_completion_is_published_when_the_turn_ends(self):
        complete = self.stream(500_000)
        self.sessions._event({"method": "turn/completed", "params": {
            "threadId": self.thread_id, "turn": {"id": self.turn_id, "status": "interrupted", "items": []}}})
        final = self.item()
        self.assert_bounded(final, len(complete))
        stored = self.sessions.output_file(self.thread_id, self.turn_id, "exec-search")
        self.assertEqual(stored.read_text(encoding="utf-8"), complete)
        self.assertEqual(final[RETENTION_FIELD]["storedBytes"], stored.stat().st_size)
        self.assertEqual(self.sessions.output_accumulators, {})

    def complete(self, output, item_id="exec-search", turn_id=None):
        self.sessions._event({"method": "item/completed", "params": {
            "threadId": self.thread_id, "turnId": turn_id or self.turn_id, "item": {
                "id": item_id, "type": "commandExecution", "aggregatedOutput": output, "status": "completed"}}})

    def stored_text(self, item_id="exec-search", turn_id=None):
        path = self.sessions.output_file(self.thread_id, turn_id or self.turn_id, item_id)
        return None if path is None else path.read_text(encoding="utf-8")

    def assert_no_partial_files(self):
        outputs = self.store.transcripts.directory_for(self.thread_id) / "outputs"
        self.assertEqual(list(outputs.glob("*.partial")) if outputs.exists() else [], [])

    def test_short_final_output_keeps_the_streamed_output_as_evidence(self):
        streamed = self.stream(200_000)
        self.complete("trimmed")
        final = self.item()
        self.assertEqual(final["aggregatedOutput"], "trimmed")
        record = final[RETENTION_FIELD]
        self.assertEqual(record["characters"], len("trimmed"))
        self.assertEqual(record["omittedCharacters"], 0)
        self.assertEqual(record["storedCharacters"], len(streamed))
        self.assertEqual(self.stored_text(), streamed)
        self.assertEqual(record["storedBytes"], len(streamed.encode("utf-8")))
        self.assert_no_partial_files()

    def test_final_output_differing_in_the_middle_replaces_the_streamed_file(self):
        streamed = self.stream(200_000)
        middle = len(streamed) // 2
        corrected = streamed[:middle] + ("X" if streamed[middle] != "X" else "Y") + streamed[middle + 1:]
        self.assertEqual(len(corrected), len(streamed))
        self.complete(corrected)
        final = self.item()
        self.assert_bounded(final, len(corrected))
        self.assertEqual(self.stored_text(), corrected)
        self.assertEqual(final[RETENTION_FIELD]["storedBytes"], len(corrected.encode("utf-8")))
        self.assert_no_partial_files()

    def test_turn_completion_items_supply_the_complete_output(self):
        self.stream(200_000)
        corrected = "turn-level output ✓\n" * 15_000
        self.sessions._event({"method": "turn/completed", "params": {
            "threadId": self.thread_id, "turn": {"id": self.turn_id, "status": "completed", "items": [
                {"id": "exec-search", "type": "commandExecution", "aggregatedOutput": corrected,
                 "status": "completed"}]}}})
        final = self.item()
        self.assert_bounded(final, len(corrected))
        self.assertEqual(self.stored_text(), corrected)
        self.assertEqual(self.sessions.output_accumulators.get(self.thread_id, {}), {})

    def test_late_completion_of_an_earlier_turn_keeps_the_later_stream(self):
        earlier = self.stream(200_000)
        later_params = {"threadId": self.thread_id, "turnId": "turn-later"}
        self.sessions._event({"method": "turn/started", "params": {
            "threadId": self.thread_id, "turn": {"id": "turn-later", "status": "inProgress", "items": []}}})
        self.sessions._event({"method": "item/started", "params": {**later_params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        for piece in unicode_deltas(120_000):
            self.sessions._event({"method": "item/commandExecution/outputDelta", "params": {
                **later_params, "itemId": "exec-search", "delta": piece}})
        self.complete(earlier)
        self.assertEqual(self.stored_text(), earlier)
        accumulators = self.sessions.output_accumulators[self.thread_id]
        self.assertEqual(list(accumulators), [("turn-later", "exec-search")])
        self.assertEqual(accumulators[("turn-later", "exec-search")].total, 120_000)

    def test_failed_output_write_keeps_the_display_and_publishes_the_journaled_output_on_download(self):
        streamed = self.stream(100_000)
        corrected = "unwritable ✓\n" * 20_000
        for final in (streamed, corrected):
            with self.subTest(reused_stream=final is streamed):
                with patch.object(OutputFile, "_flush_locked", side_effect=OSError("disk full")):
                    self.complete(final)
                record = self.item()[RETENTION_FIELD]
                self.assertEqual(record["characters"], len(final))
                self.assertNotIn("storedBytes", record)
                self.assert_no_partial_files()
                self.assertEqual(self.stored_text(), final)  # From the journal's evidence lines.
                self.stream(100_000, keep=False)

    def test_event_replay_ring_keeps_a_character_budget(self):
        from agent_coord.codex_app_server import EVENT_REPLAY_CHARACTERS, event_characters
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        delta = "日本語✓" * 1_000_000
        for _ in range(12):
            self.sessions._event({"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": "exec-search", "delta": delta}})
        with self.sessions.lock:
            retained = sum(event_characters(event) for event in self.sessions.events)
        self.assertLessEqual(retained, EVENT_REPLAY_CHARACTERS)
        self.assertGreater(retained, EVENT_REPLAY_CHARACTERS - 2 * len(delta))

    def test_growing_shortened_output_changes_the_saved_turn_stamp(self):
        from agent_coord.transcript_store import _quick_turn_stamp
        display, record = bounded_display("a" * 100_000)
        grown_display, grown_record = bounded_display("a" * 100_001)
        self.assertEqual(len(display) - len(str(record["omittedCharacters"])),
                         len(grown_display) - len(str(grown_record["omittedCharacters"])))
        same_display = {"id": "t", "items": [{"id": "x", "aggregatedOutput": display, RETENTION_FIELD: record}]}
        grown = {"id": "t", "items": [{"id": "x", "aggregatedOutput": display,
                                       RETENTION_FIELD: {**record, "characters": record["characters"] + 1}}]}
        self.assertNotEqual(_quick_turn_stamp(same_display), _quick_turn_stamp(grown))

    def test_saved_in_progress_row_is_shortened_in_the_recent_window(self):
        complete = "in progress ✓\n" * 20_000
        turn = {"id": "running", "status": "inProgress", "items": [
            {"id": "exec-running", "type": "commandExecution", "aggregatedOutput": complete}]}
        transcripts = self.store.transcripts
        with patch.object(transcripts, "_retained", side_effect=lambda thread_id, value, **_: value):
            transcripts.save_turns(self.thread_id, {"id": self.thread_id, "turns": [turn]})
        window = transcripts.read_window(self.thread_id)
        running = next(turn for turn in window["turns"] if turn["id"] == "running")
        self.assert_bounded(running["items"][0], len(complete))

    def test_download_requires_the_size_its_record_names(self):
        complete = self.stream(100_000)
        self.complete(complete)
        path = self.sessions.output_file(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(path)
        path.write_text(complete + "other revision", encoding="utf-8")
        self.assertIsNone(self.sessions.output_file(self.thread_id, self.turn_id, "exec-search"))

    def test_large_started_snapshot_continues_with_deltas(self):
        prefix = "started ✓\n" * 12_000
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": prefix, "status": "inProgress"}}})
        self.sessions._event({"method": "item/commandExecution/outputDelta", "params": {
            **self.params, "itemId": "exec-search", "delta": "END"}})
        self.sessions._event({"method": "turn/completed", "params": {
            "threadId": self.thread_id, "turn": {"id": self.turn_id, "status": "interrupted", "items": []}}})
        final = self.item()
        self.assert_bounded(final, len(prefix) + 3)
        self.assertEqual(self.stored_text(), prefix + "END")
        self.assertEqual(final[RETENTION_FIELD]["storedBytes"], len((prefix + "END").encode("utf-8")))

    def test_live_writers_do_no_disk_work_until_flushed_outside_locks(self):
        path = self.store.transcripts.output_path(self.thread_id, self.turn_id, "lazy")
        writer = self.store.transcripts.output_writer(self.thread_id, self.turn_id, "lazy")
        writer.write("x" * (output_retention.INLINE_FLUSH_BYTES + 1))
        self.assertEqual(list(path.parent.glob(path.name + "*")) if path.parent.exists() else [], [])
        self.assertEqual(writer.finish()[0], output_retention.INLINE_FLUSH_BYTES + 1)
        self.assertEqual(published(path, "x" * (output_retention.INLINE_FLUSH_BYTES + 1)).stat().st_size,
                         output_retention.INLINE_FLUSH_BYTES + 1)

    def end_turn(self, status="interrupted", items=()):
        self.sessions._event({"method": "turn/completed", "params": {
            "threadId": self.thread_id, "turn": {"id": self.turn_id, "status": status, "items": list(items)}}})

    def test_handover_checkpoint_is_continued_by_the_next_runtime(self):
        before = self.stream(150_000)
        self.sessions.checkpoint_streaming_outputs()
        # The old runtime stops; the next one has only the saved display and record.
        self.sessions._abandon_outputs()
        self.assertEqual(self.sessions.output_accumulators, {})
        record = self.item()[RETENTION_FIELD]
        self.assertEqual(record["checkpointCharacters"], len(before))
        self.assertIsNone(self.sessions.output_file(self.thread_id, self.turn_id, "exec-search"))
        after = "".join(unicode_deltas(30_000))
        for start in range(0, len(after), 4096):
            self.sessions._event({"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": "exec-search", "delta": after[start:start + 4096]}})
        self.end_turn()
        final = self.item()
        self.assert_bounded(final, len(before) + len(after))
        self.assertNotIn("checkpointBytes", final[RETENTION_FIELD])
        self.assertEqual(self.stored_text(), before + after)

    def test_a_file_replaced_with_other_bytes_of_the_same_size_is_not_served(self):
        complete = self.stream(100_000)
        self.complete(complete)
        path = self.sessions.output_file(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(path)
        data = path.read_bytes()
        path.write_bytes(data[:-1] + (b"x" if data[-1:] != b"x" else b"y"))
        self.assertIsNone(self.sessions.output_file(self.thread_id, self.turn_id, "exec-search"))

    def test_short_unfinished_snapshot_replaces_what_streamed(self):
        self.stream(100_000)
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": "B" * 100, "status": "inProgress"}}})
        self.sessions._event({"method": "item/commandExecution/outputDelta", "params": {
            **self.params, "itemId": "exec-search", "delta": "Z"}})
        self.end_turn()
        final = self.item()
        self.assertEqual(final["aggregatedOutput"], "B" * 100 + "Z")
        self.assertNotIn(RETENTION_FIELD, final)
        self.assertIsNone(self.sessions.output_file(self.thread_id, self.turn_id, "exec-search"))

    def test_output_inside_a_turn_started_snapshot_continues_with_deltas(self):
        prefix = "turn snapshot ✓\n" * 8_000
        self.sessions._event({"method": "turn/started", "params": {"threadId": self.thread_id, "turn": {
            "id": self.turn_id, "status": "inProgress", "items": [{
                "id": "exec-search", "type": "commandExecution", "aggregatedOutput": prefix, "status": "inProgress"}]}}})
        self.sessions._event({"method": "item/commandExecution/outputDelta", "params": {
            **self.params, "itemId": "exec-search", "delta": "!"}})
        self.end_turn()
        self.assert_bounded(self.item(), len(prefix) + 1)
        self.assertEqual(self.stored_text(), prefix + "!")

    def test_partial_files_of_stopped_processes_are_kept_as_evidence(self):
        outputs = self.store.transcripts.directory_for(self.thread_id) / "outputs"
        outputs.mkdir(parents=True, exist_ok=True)
        stopped = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                                 capture_output=True, text=True, check=True).stdout.strip()
        orphan = outputs / f"other.txt.{stopped}.0123.partial"
        running = outputs / f"other.txt.{os.getppid()}.4567.partial"
        orphan.write_text("left by a stopped process")
        running.write_text("written by a running process")
        OutputFile._swept_directories.discard(str(outputs))
        writer = self.store.transcripts.output_writer(self.thread_id, self.turn_id, "exec-new")
        writer.write("new")
        writer.finish()
        self.assertFalse(orphan.exists())
        salvaged = list(outputs.glob("*.salvaged"))
        self.assertEqual([path.read_text() for path in salvaged], ["left by a stopped process"])
        self.assertTrue(running.exists())

    def save_legacy_row(self, complete, turn_id="legacy", item_id="exec-legacy"):
        turn = {"id": turn_id, "status": "completed", "items": [
            {"id": item_id, "type": "commandExecution", "aggregatedOutput": complete}]}
        with patch.object(self.store.transcripts, "_retained", side_effect=lambda thread_id, value, **_: value):
            self.store.transcripts.save_turns(self.thread_id, {"id": self.thread_id, "turns": [turn]})

    def published_outputs(self, item_id, turn_id=None):
        base = self.store.transcripts.output_path(self.thread_id, turn_id or self.turn_id, item_id)
        return sorted(base.parent.glob(base.stem + ".*" + base.suffix)) if base.parent.exists() else []

    def test_reading_a_saved_row_never_replaces_another_revision(self):
        transcripts = self.store.transcripts
        older = "older revision ✓\n" * 20_000
        self.save_legacy_row(older)
        newer = "newer revision ✓\n" * 30_000
        self.assertIsNotNone(transcripts.store_output(self.thread_id, "legacy", "exec-legacy", newer))
        read = transcripts.read_turn_full(self.thread_id, "legacy")
        self.assertEqual(read["items"][0][RETENTION_FIELD]["characters"], len(older))
        base = transcripts.output_path(self.thread_id, "legacy", "exec-legacy")
        self.assertEqual(published(base, newer).read_text(encoding="utf-8"), newer)
        # The saved row names its own revision, which is served exactly.
        self.assertEqual(self.sessions.output_file(self.thread_id, "legacy", "exec-legacy").read_text(encoding="utf-8"),
                         older)

    def test_download_serves_the_verified_open_file_even_if_the_path_is_replaced(self):
        complete = self.stream(100_000)
        self.complete(complete)
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            path = published(self.store.transcripts.output_path(self.thread_id, self.turn_id, "exec-search"), complete)
            replacement = path.with_name("replacement")
            replacement.write_text("x" * len(complete.encode("utf-8")), encoding="utf-8")
            os.replace(replacement, path)
            self.assertEqual(handle.read().decode("utf-8"), complete)
        self.assertIsNone(self.sessions.open_output(self.thread_id, self.turn_id, "exec-search"))

    def test_a_complete_handover_checkpoint_becomes_the_stored_output_when_the_turn_ends(self):
        before = self.stream(150_000)
        self.sessions.checkpoint_streaming_outputs()
        self.sessions._abandon_outputs()
        self.end_turn()
        record = self.item()[RETENTION_FIELD]
        self.assertEqual(record["storedBytes"], len(before.encode("utf-8")))
        self.assertNotIn("checkpointBytes", record)
        self.assertEqual(self.stored_text(), before)

    def resident_shortened_item(self, characters, item_id="exec-search"):
        """A resident in-progress item restored from a saved display, as after a crash."""
        display, record = bounded_display("A" * characters)
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": item_id, "type": "commandExecution", "aggregatedOutput": display, RETENTION_FIELD: record,
            "status": "inProgress"}}})
        self.sessions._abandon_outputs()
        for path in (self.store.transcripts.directory_for(self.thread_id) / "outputs").glob("*.salvaged"):
            path.unlink()

    def delta(self, text, item_id="exec-search"):
        self.sessions._event({"method": "item/commandExecution/outputDelta", "params": {
            **self.params, "itemId": item_id, "delta": text}})

    def test_journal_recovery_publishes_content_matching_its_digest(self):
        transcripts = self.store.transcripts
        for _ in range(75):
            transcripts.append_live(self.thread_id, {"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": "exec-search", "delta": "A" * 4000}})
        retained = retain_item({"id": "exec-search", "type": "commandExecution", "aggregatedOutput": "A" * 300_000,
                                "status": "completed"}, lambda item_id, text: None)
        turn = {"id": self.turn_id, "status": "completed", "items": [retained]}
        transcripts.save_turns(self.thread_id, {"id": self.thread_id, "turns": [turn]})
        saved = transcripts.read_turn_full(self.thread_id, self.turn_id)["items"][0][RETENTION_FIELD]
        self.assertEqual(saved["storedBytes"], 300_000)
        self.assertNotIn("contentSha256", saved)

    def test_journal_recovery_of_many_outputs_holds_few_descriptors(self):
        transcripts = self.store.transcripts
        items = [f"exec-{index}" for index in range(60)]
        for item_id in items:
            transcripts.append_live(self.thread_id, {"method": "item/started", "params": {**self.params, "item": {
                "id": item_id, "type": "commandExecution", "aggregatedOutput": None}}})
        for _ in range(30):
            for item_id in items:
                transcripts.append_live(self.thread_id, {"method": "item/commandExecution/outputDelta", "params": {
                    **self.params, "itemId": item_id, "delta": "x" * 4000}})
        turn = {"id": self.turn_id, "status": "completed", "items": [
            {"id": item_id, "type": "commandExecution", "aggregatedOutput": bounded_display("x" * 120_000)[0],
             RETENTION_FIELD: bounded_display("x" * 120_000)[1], "status": "completed"} for item_id in items]}
        opened, peak = set(), [0]
        original_open, original_fail = OutputFile._open_locked, OutputFile._fail
        original_release, original_finish = OutputFile.release, OutputFile.finish

        def open_locked(writer):
            descriptor = original_open(writer)
            opened.add(id(writer))
            peak[0] = max(peak[0], len(opened))
            return descriptor

        def closing(original):
            def wrapper(writer, *args, **kwargs):
                try:
                    return original(writer, *args, **kwargs)
                finally:
                    opened.discard(id(writer))
            return wrapper

        with patch.object(output_retention.OutputFile, "_open_locked", open_locked), \
                patch.object(output_retention.OutputFile, "_fail", closing(original_fail)), \
                patch.object(output_retention.OutputFile, "release", closing(original_release)), \
                patch.object(output_retention.OutputFile, "finish", closing(original_finish)), \
                patch("agent_coord.transcript_store.JOURNAL_RECOVERY_BUFFER_CHARACTERS", 200_000):
            transcripts.save_turns(self.thread_id, {"id": self.thread_id, "turns": [turn]})
        saved = transcripts.read_turn_full(self.thread_id, self.turn_id)["items"]
        self.assertTrue(all(item[RETENTION_FIELD]["storedBytes"] == 120_000 for item in saved))
        self.assertLessEqual(peak[0], 60)
        self.assertLess(peak[0], 20, "descriptors are released after each budgeted flush")

    def test_a_resumed_item_never_serves_an_older_saved_output(self):
        self.save_legacy_row("A" * 100_000, turn_id=self.turn_id, item_id="exec-legacy")
        saved = self.store.transcripts.read_turn_full(self.thread_id, self.turn_id)["items"][0]
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            **saved, "status": "inProgress"}}})
        self.sessions._abandon_outputs()
        self.delta("B" * 20_000, item_id="exec-legacy")
        self.assertEqual(self.item("exec-legacy")[RETENTION_FIELD]["characters"], 120_000)
        self.assertIsNone(self.sessions.open_output(self.thread_id, self.turn_id, "exec-legacy"))

    def test_the_saved_turn_changes_when_its_output_digest_is_recorded(self):
        from agent_coord.transcript_store import _quick_turn_stamp
        display, record = bounded_display("A" * 100_000)
        turn = {"id": "t", "items": [{"id": "i", "aggregatedOutput": display, RETENTION_FIELD: dict(record,
                                                                                               storedBytes=100_000)}]}
        before = _quick_turn_stamp(turn)
        turn["items"][0][RETENTION_FIELD]["storedSha256"] = "0" * 64
        self.assertNotEqual(_quick_turn_stamp(turn), before)

    def test_a_running_item_never_serves_the_previous_saved_revision(self):
        self.save_legacy_row("A" * 100_000, turn_id=self.turn_id, item_id="exec-legacy")
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-legacy", "type": "commandExecution", "aggregatedOutput": "B" * 100_000,
            "status": "inProgress"}}})
        self.assertIsNone(self.sessions.open_output(self.thread_id, self.turn_id, "exec-legacy"))
        self.delta("B", item_id="exec-legacy")
        self.assertIsNone(self.sessions.open_output(self.thread_id, self.turn_id, "exec-legacy"))

    def test_the_saved_row_records_the_digest_of_a_published_output(self):
        complete = self.stream(200_000)
        self.end_turn()
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        saved = next(item for item in self.store.transcripts.read_turn_full(self.thread_id, self.turn_id)["items"]
                     if item["id"] == "exec-search")
        self.assertEqual(saved[RETENTION_FIELD]["storedSha256"],
                         hashlib.sha256(complete.encode("utf-8")).hexdigest())

    def test_streaming_writers_hold_no_descriptors_between_batches(self):
        for index in range(40):
            self.stream(150_000, item_id=f"exec-{index}", keep=False)
        writers = [accumulator.writer for accumulator in self.sessions.output_accumulators[self.thread_id].values()]
        self.assertEqual(len(writers), 40)
        self.assertEqual([writer for writer in writers if writer.fd is not None], [])

    def test_repeated_identical_snapshots_leave_one_output_file(self):
        snapshot = "same snapshot ✓\n" * 20_000
        for _ in range(4):
            self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
                "id": "exec-search", "type": "commandExecution", "aggregatedOutput": snapshot,
                "status": "inProgress"}}})
        self.complete(snapshot)
        outputs = self.store.transcripts.directory_for(self.thread_id) / "outputs"
        self.assertEqual(list(outputs.glob("*.salvaged")), [])
        self.assertEqual(self.stored_text(), snapshot)

    def test_downloads_follow_the_resident_item(self):
        complete = self.stream(100_000)
        self.complete(complete)
        self.end_turn("completed")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        handle.close()
        # A finished item whose newer output could not be published never serves the older file.
        with self.sessions.lock:
            record = self.sessions._history_item(self.sessions.histories[self.thread_id], self.turn_id,
                                                 "exec-search")[RETENTION_FIELD]
            output_retention.unmark_stored(record)
        self.assertIsNone(self.sessions.open_output(self.thread_id, self.turn_id, "exec-search"))

    def test_a_finished_output_is_published_by_exactly_one_caller(self):
        complete = self.stream(300_000)
        original = OutputFile.finish
        calls = []

        def finish(writer, *args, **kwargs):
            calls.append(writer)
            # Another provider callback completes output work while this one publishes.
            self.sessions._complete_output_io()
            return original(writer, *args, **kwargs)

        with patch.object(OutputFile, "finish", finish):
            self.end_turn()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.stored_text(), complete)

    def test_only_unstored_outputs_are_kept_as_evidence(self):
        failed = "F" * 100_000
        with patch.object(self.store.transcripts, "store_output", return_value=None):
            self.sessions._event({"method": "item/completed", "params": {**self.params, "item": {
                "id": "exec-failed", "type": "commandExecution", "aggregatedOutput": failed, "status": "completed"}}})
        self.sessions._event({"method": "item/completed", "params": {**self.params, "item": {
            "id": "exec-stored", "type": "commandExecution", "aggregatedOutput": "S" * 2_000_000,
            "status": "completed"}}})
        kept = self.evidence_texts()
        self.assertEqual(kept, {"exec-failed": failed})
        self.assertLess(max(len(json.dumps(event)) for event in self.store.transcripts.read_live_events(self.thread_id)),
                        100_000)

    def test_a_recovered_correction_is_served_while_its_item_is_resident(self):
        streamed = self.stream(160_000)
        corrected = streamed[:80_000] + "CORRECTED-MIDDLE" + streamed[80_016:]
        with patch.object(self.store.transcripts, "store_output", return_value=None):
            self.complete(corrected)
        self.end_turn("completed")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), corrected)

    def test_a_delayed_publication_never_replaces_a_newer_correction(self):
        streamed = self.stream(160_000)
        corrected = streamed[:79_999] + "Q" + streamed[80_000:]
        original = OutputFile.finish
        delayed = []

        def finish(writer, *args, **kwargs):
            if not delayed:
                delayed.append(writer)
                # While the streamed output is being published, the provider corrects it.
                self.complete(corrected)
            return original(writer, *args, **kwargs)

        with patch.object(OutputFile, "finish", finish):
            self.end_turn()
        self.assertEqual(self.item()["aggregatedOutput"][-10:], corrected[-10:])
        self.assertEqual(self.stored_text(), corrected)
        record = self.item()[RETENTION_FIELD]
        self.assertEqual(record["storedSha256"], hashlib.sha256(corrected.encode("utf-8")).hexdigest())
        # The streamed revision is kept at its own address.
        self.assertEqual(published(self.store.transcripts.output_path(self.thread_id, self.turn_id, "exec-search"),
                                   streamed).read_text(encoding="utf-8"), streamed)

    def test_a_journal_failure_never_blocks_turn_completion(self):
        self.stream(160_000)
        corrected = "C" * 160_000
        with patch.object(self.store.transcripts, "store_output", return_value=None), \
                patch.object(self.store.transcripts, "append_live", side_effect=PermissionError("read-only")):
            self.end_turn("completed", [{"id": "exec-search", "type": "commandExecution",
                                         "aggregatedOutput": corrected, "status": "completed"}])
        with self.sessions.lock:
            self.assertEqual(self.sessions.histories[self.thread_id]["turns"][-1]["status"], "completed")
        self.assertNotIn(self.thread_id, self.sessions.active)

    def test_an_output_recovered_from_the_journal_is_served_while_resident(self):
        transcripts = self.store.transcripts
        complete = "".join(unicode_deltas(100_000))
        transcripts.append_live(self.thread_id, {"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None}}})
        for start in range(0, len(complete), 4096):
            transcripts.append_live(self.thread_id, {"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": "exec-search", "delta": complete[start:start + 4096]}})
        display, record = bounded_display(complete)
        with self.sessions.lock:
            self.sessions.histories[self.thread_id]["turns"][-1]["items"].append({
                "id": "exec-search", "type": "commandExecution", "aggregatedOutput": display,
                RETENTION_FIELD: record, "status": "inProgress"})
        self.end_turn()
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.assertEqual(self.stored_text(), complete)

    def test_closing_the_runtime_checkpoints_streaming_output(self):
        before = self.stream(150_000)
        self.sessions.close()
        record = self.item()[RETENTION_FIELD]
        # The closed runtime leaves the output finished or checkpointed, never only in memory.
        self.assertEqual(record.get("storedBytes", record.get("checkpointBytes")), len(before.encode("utf-8")))
        path = published(self.store.transcripts.output_path(self.thread_id, self.turn_id, "exec-search"), before)
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_live_journal_reconstruction_is_bounded(self):
        transcripts = self.store.transcripts
        total = 0
        transcripts.append_live(self.thread_id, {"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": ""}}})
        for piece in unicode_deltas(1_500_000):
            total += len(piece)
            transcripts.append_live(self.thread_id, {"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": "exec-search", "delta": piece}})
        turn = transcripts.reconstruct_live_turn(self.thread_id)
        item = next(item for item in turn["items"] if item["id"] == "exec-search")
        self.assert_bounded(item, total)

    def test_saved_oversized_row_is_shortened_on_read_and_its_output_kept(self):
        complete = "legacy line ✓\n" * 20_000
        turn = {"id": "legacy", "status": "completed", "items": [
            {"id": "exec-legacy", "type": "commandExecution", "aggregatedOutput": complete}]}
        transcripts = self.store.transcripts
        with patch.object(transcripts, "_retained", side_effect=lambda thread_id, value, **_: value):
            transcripts.save_turns(self.thread_id, {"id": self.thread_id, "turns": [turn]})
        directory = transcripts.directory_for(self.thread_id)
        self.assertGreater((directory / "turns.full.jsonl").stat().st_size, len(complete))
        read = transcripts.read_turn_full(self.thread_id, "legacy")
        self.assert_bounded(read["items"][0], len(complete))
        self.assertEqual(published(transcripts.output_path(self.thread_id, "legacy", "exec-legacy"), complete)
                         .read_text(encoding="utf-8"), complete)

    def test_items_with_the_same_identity_in_different_turns_keep_separate_outputs(self):
        first, second = "first ✓\n" * 20_000, "second ✓\n" * 20_000
        turns = [{"id": turn_id, "status": "completed", "items": [
            {"id": "item_0", "type": "commandExecution", "aggregatedOutput": output}]}
            for turn_id, output in (("turn-a", first), ("turn-b", second))]
        self.store.transcripts.save_turns(self.thread_id, {"id": self.thread_id, "turns": turns})
        self.assertEqual(self.sessions.output_file(self.thread_id, "turn-a", "item_0").read_text(encoding="utf-8"), first)
        self.assertEqual(self.sessions.output_file(self.thread_id, "turn-b", "item_0").read_text(encoding="utf-8"), second)

    def test_streaming_tens_of_megabytes_keeps_memory_and_work_bounded(self):
        # Regression for agent-coord-0c5i: 74.8M characters retained 18.4 GiB.
        total = 20_000_000
        tracemalloc.start()
        try:
            started = time.perf_counter()
            self.stream(total, keep=False)
            elapsed = time.perf_counter() - started
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assert_bounded(self.item(), total)
        # The complete output is never resident: a single wide copy would be 80 MB.
        # What remains is the event replay buffer (1500 deltas of 16 KB) and the display.
        replay_buffer = self.sessions.events.maxlen * 4096 * 4
        self.assertLess(peak, replay_buffer + 8 * 1024 * 1024)
        self.assertLess(elapsed, 30)


    # Round 12: revision identity, journal markers, bounded evidence and checkpoint cleanup.

    def journal_entries(self, thread_id=None):
        """Every line of the conversation's kept and live journals, oldest first."""
        transcripts = self.store.transcripts
        return [entry for path in transcripts._journal_files(thread_id or self.thread_id)
                for entry in _journal_file_frames(path)]

    def evidence_texts(self):
        """Complete outputs the journals keep on evidence lines, by item."""
        kept = {}
        for entry in self.journal_entries():
            if entry.get("journalEvidence") and isinstance(entry.get("text"), str):
                kept[entry["item"]] = (kept.get(entry["item"], "") if entry["offset"] else "") + entry["text"]
        return kept

    def stream_text(self, text, item_id="exec-search"):
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": item_id, "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        for start in range(0, len(text), 4000):
            self.delta(text[start:start + 4000], item_id)

    def test_a_pending_publication_never_gives_its_digest_to_another_revision_of_the_same_length(self):
        first = "A" * 160_000
        second = "A" * 79_999 + "Q" + "A" * 80_000
        with patch.object(self.sessions, "_complete_output_io"):
            # Both revisions of the item finish streaming before either file is published.
            self.stream_text(first)
            with self.sessions.lock:
                self.sessions._finish_outputs_locked(self.thread_id, self.turn_id)
            self.stream_text(second)
            with self.sessions.lock:
                self.sessions._finish_outputs_locked(self.thread_id, self.turn_id)
        self.assertEqual(len(self.sessions.pending_output_files), 2)
        self.sessions._complete_output_io()
        record = self.item()[RETENTION_FIELD]
        digest = hashlib.sha256(second.encode()).hexdigest()
        self.assertEqual(record["storedSha256"], digest)
        stored = self.store.transcripts.stored_output_path(self.thread_id, self.turn_id, "exec-search", digest)
        self.assertEqual(stored.read_text(encoding="utf-8"), second)

    def test_journal_recovery_never_attributes_its_output_to_another_revision(self):
        self.stream_text("B" * 100_000)
        record = self.item()[RETENTION_FIELD]
        # As after a restart: the saved record remains, its stream does not.
        with self.sessions.lock:
            self.sessions.output_accumulators.pop(self.thread_id).popitem()[1].abandon(keep=False)
        recovered = published(self.store.transcripts.output_path(self.thread_id, self.turn_id, "exec-search"),
                              "B" * 100_000)
        recovered.parent.mkdir(parents=True, exist_ok=True)
        recovered.write_text("B" * 100_000, encoding="utf-8")
        digest = hashlib.sha256(recovered.read_bytes()).hexdigest()
        outputs = {(self.turn_id, "exec-search"): (100_000, digest, 100_000, "an-earlier-revision")}
        self.sessions.record_recovered_outputs(self.thread_id, outputs)
        self.assertNotIn("storedSha256", self.item()[RETENTION_FIELD])
        outputs = {(self.turn_id, "exec-search"): (100_000, digest, 100_000, record["outputRevision"])}
        self.sessions.record_recovered_outputs(self.thread_id, outputs)
        self.assertEqual(self.item()[RETENTION_FIELD]["storedSha256"], digest)

    def test_journal_recovery_publishes_a_complete_frame_after_a_shortened_one(self):
        transcripts = self.store.transcripts
        first, corrected = "A" * 150_000, "A" * 70_000 + "CORRECTED" + "A" * 79_991
        shown, shown_record = bounded_display(first)
        shown_record.update(storedBytes=150_000, storedSha256=hashlib.sha256(first.encode()).hexdigest())
        for value, record in ((shown, shown_record), (corrected, None)):
            item = {"id": "exec-search", "type": "commandExecution", "aggregatedOutput": value, "status": "completed"}
            if record is not None:
                item[RETENTION_FIELD] = record
            transcripts.append_live(self.thread_id, {"method": "item/completed", "params": {**self.params, "item": item}})
        display, record = bounded_display(corrected)
        record["contentSha256"] = hashlib.sha256(corrected.encode()).hexdigest()
        transcripts.save_turns(self.thread_id, {"id": self.thread_id, "turns": [{"id": self.turn_id, "status": "completed",
            "items": [{"id": "exec-search", "type": "commandExecution", "aggregatedOutput": display,
                       RETENTION_FIELD: record, "status": "completed"}]}]})
        saved = transcripts.read_turn_full(self.thread_id, self.turn_id)["items"][0][RETENTION_FIELD]
        self.assertEqual(saved.get("storedSha256"), record["contentSha256"])

    def test_a_finished_turn_is_reconstructed_finished_from_the_journal_of_an_unstored_correction(self):
        self.stream_text("A" * 160_000)
        corrected = "B" * 160_000
        with patch.object(self.store.transcripts, "store_output", return_value=None), \
                patch.object(self.sessions, "_save_history"):
            # The process stops after the event and before the turn is saved.
            self.end_turn("completed", [{"id": "exec-search", "type": "commandExecution",
                                         "aggregatedOutput": corrected, "status": "completed"}])
        turn = self.store.transcripts.reconstruct_live_turn(self.thread_id)
        self.assertEqual(turn["status"], "completed")
        item = next(item for item in turn["items"] if item["id"] == "exec-search")
        self.assertEqual(item["status"], "completed")
        self.assertTrue(item["aggregatedOutput"].endswith("B" * 1000))
        self.assertEqual(self.evidence_texts(), {"exec-search": corrected})

    def test_a_record_without_a_digest_is_never_certified_by_a_complete_value(self):
        transcripts = self.store.transcripts
        resumed = "A" * 262_143 + "!"
        correction = "B" * 262_144
        transcripts.append_live(self.thread_id, {"method": "item/completed", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": correction}}})
        # A record resumed after a restart counts its characters but has no digest.
        display, record = bounded_display(resumed)
        transcripts.save_turns(self.thread_id, {"id": self.thread_id, "turns": [{"id": self.turn_id,
            "status": "completed", "items": [{"id": "exec-search", "type": "commandExecution",
                                              "aggregatedOutput": display, RETENTION_FIELD: record}]}]})
        saved = transcripts.read_turn_full(self.thread_id, self.turn_id)["items"][0][RETENTION_FIELD]
        self.assertNotIn("storedSha256", saved)

    def test_deltas_without_their_stream_start_never_certify_a_record_without_a_digest(self):
        transcripts = self.store.transcripts
        # The stream's start was retired with an earlier save; later deltas supply another revision.
        for _ in range(64):
            transcripts.append_live(self.thread_id, {"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": "exec-search", "delta": "B" * 4096}})
        display, record = bounded_display("A" * 262_143 + "!")
        transcripts.save_turns(self.thread_id, {"id": self.thread_id, "turns": [{"id": self.turn_id,
            "status": "interrupted", "items": [{"id": "exec-search", "type": "commandExecution",
                                                "aggregatedOutput": display, RETENTION_FIELD: record}]}]})
        saved = transcripts.read_turn_full(self.thread_id, self.turn_id)["items"][0][RETENTION_FIELD]
        self.assertNotIn("storedSha256", saved)

    def test_an_empty_starting_value_begins_a_recoverable_stream(self):
        transcripts = self.store.transcripts
        complete = "".join(unicode_deltas(262_144))
        transcripts.append_live(self.thread_id, {"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": ""}}})
        for start in range(0, len(complete), 4096):
            transcripts.append_live(self.thread_id, {"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": "exec-search", "delta": complete[start:start + 4096]}})
        display, record = bounded_display(complete)
        transcripts.save_turns(self.thread_id, {"id": self.thread_id, "turns": [{"id": self.turn_id,
            "status": "interrupted", "items": [{"id": "exec-search", "type": "commandExecution",
                                                "aggregatedOutput": display, RETENTION_FIELD: record}]}]})
        saved = transcripts.read_turn_full(self.thread_id, self.turn_id)["items"][0][RETENTION_FIELD]
        self.assertEqual(saved["storedSha256"], hashlib.sha256(complete.encode()).hexdigest())

    def cold_item(self, item_id="exec-search"):
        """The item as a new process reads it: saved rows and the live journal."""
        fresh = CoordinationStore(self.root / "coord.sqlite3")
        try:
            history = read_history(fresh, self.thread_id)
        finally:
            fresh.transcripts.close()
        turn = next(turn for turn in history["turns"] if turn["id"] == self.turn_id)
        return next(item for item in turn["items"] if item["id"] == item_id)

    def stall_journal_write(self, marker, transcripts=None):
        """Pause the journal write of the line carrying ``marker``; returns (patch, reached, release)."""
        transcripts = transcripts or self.store.transcripts
        original = type(transcripts)._write_live
        reached, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def write(journal, fd, data):
            if marker.encode() in data:
                reached.set()
                release.wait(5)
            return original(journal, fd, data)

        return patch.object(type(transcripts), "_write_live", staticmethod(write)), reached, release

    def journal_text(self):
        live = self.store.transcripts.directory_for(self.thread_id) / "live.jsonl"
        return live.read_text(encoding="utf-8") if live.exists() else ""

    def save_now(self, sessions=None):
        sessions = sessions or self.sessions
        with sessions.lock:
            sessions._dirty_history(self.thread_id)
        list(sessions._persist_history(self.thread_id))
        self.settled(sessions)

    def settled(self, sessions=None):
        """Wait for the journal writer to perform what saves queued (retirement, rotation)."""
        (sessions or self.sessions).store.transcripts.drain_live(self.thread_id)

    def restarted_sessions(self):
        """The runtime of the next process over the same database."""
        self.sessions.close()
        self.store.transcripts.close()
        store = CoordinationStore(self.root / "coord.sqlite3")
        sessions = BrowserSessions(store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(store.transcripts.close)
        self.addCleanup(sessions.close)
        return sessions

    def fresh_read(self, sessions_history=False):
        fresh = CoordinationStore(self.root / "coord.sqlite3")
        try:
            return read_history(fresh, self.thread_id)
        finally:
            fresh.transcripts.close()

    def test_a_cold_read_replays_the_journal_it_opened_onto_the_rows_read_with_their_coverage(self):
        self.stream_text("alpha")
        self.save_now()
        with patch.object(self.sessions, "_save_history"):
            self.delta("-one")  # Journaled; the rows still hold "alpha".
        fresh = CoordinationStore(self.root / "coord.sqlite3")
        self.addCleanup(fresh.transcripts.close)
        original = fresh.transcripts._merge_live_tail
        read, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def paused(*args, **kwargs):
            read.set()  # The rows and their coverage are read; the journal is not yet replayed.
            release.wait(5)
            return original(*args, **kwargs)

        result = {}
        with patch.object(fresh.transcripts, "_merge_live_tail", side_effect=paused):
            reader = threading.Thread(target=lambda: result.update(history=read_history(fresh, self.thread_id)))
            reader.start()
            self.assertTrue(read.wait(5))
            with patch.object(self.sessions, "_save_history"):
                self.delta("-two")
            self.save_now()  # Commits alpha-one-two with newer coverage and retires the journal.
            self.assertEqual(self.journal_text(), "")
            release.set()
            reader.join(5)
        turn = next(turn for turn in result["history"]["turns"] if turn["id"] == self.turn_id)
        # The rows read hold "alpha"; the journal opened before them holds "-one" and "-two".
        self.assertEqual(next(item for item in turn["items"] if item["id"] == "exec-search")["aggregatedOutput"],
                         "alpha-one-two")
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one-two")

    def test_a_retired_journal_is_a_new_file_so_offsets_recorded_in_the_old_one_never_cover_later_frames(self):
        self.stream_text("alpha-one-two-three")
        self.save_now()
        self.assertEqual(self.journal_text(), "")
        with patch.object(self.sessions, "_save_history"):
            self.delta("-four")
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one-two-three-four")

    def test_a_damaged_published_file_is_repaired_by_a_correct_resend(self):
        transcripts = self.store.transcripts
        text = "rg: ✓ 🙂 match\n" * 20_000
        base = transcripts.output_path(self.thread_id, self.turn_id, "exec-search")
        target = published(base, text)

        def damage():
            data = bytearray(target.read_bytes())
            data[50_000] ^= 0x01
            target.write_bytes(bytes(data))

        transcripts.output_path(self.thread_id, self.turn_id, "exec-search").parent.mkdir(parents=True, exist_ok=True)
        output_retention.store_complete_output(base, text)
        damage()
        output_retention.store_complete_output(base, text)
        self.assertEqual(target.read_text(encoding="utf-8"), text)
        damage()
        writer = OutputFile(base)
        writer.write(text)
        writer.finish()
        self.assertEqual(target.read_text(encoding="utf-8"), text)

    def test_journal_recovery_publishes_a_correction_after_an_earlier_shortened_frame(self):
        first = "A" * 150_000
        corrected = "A" * 70_000 + "CORRECTED-MIDDLE" + "A" * 79_984
        self.complete(first)
        self.assertEqual(self.stored_text(), first)
        with patch.object(self.store.transcripts, "store_output", return_value=None):
            self.complete(corrected)
        self.assertNotIn("storedBytes", self.item()[RETENTION_FIELD])
        self.end_turn("completed")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.assertEqual(self.stored_text(), corrected)
        self.sessions.histories.pop(self.thread_id, None)
        saved = self.store.transcripts.read_turn_full(self.thread_id, self.turn_id)
        record = next(item for item in saved["items"] if item["id"] == "exec-search")[RETENTION_FIELD]
        self.assertEqual(record["storedSha256"], hashlib.sha256(corrected.encode()).hexdigest())

    # The live journal: each turn rebuilt from its own checkpoint and frames; retired after a save.

    def deltas_unsaved(self, *texts):
        """Apply deltas that only the live journal holds (no save is scheduled)."""
        with patch.object(self.sessions, "_save_history"):
            for text in texts:
                self.delta(text)

    def live_path(self, thread_id=None):
        return self.store.transcripts.directory_for(thread_id or self.thread_id) / "live.jsonl"

    def reloaded(self):
        """The session as a new process has it: history read from rows and journal, journal unexamined."""
        transcripts = self.store.transcripts
        with transcripts._live_lock:
            journal = transcripts._journals.pop(self.thread_id, None)
        if journal is not None:
            transcripts._release_descriptor(journal)
        self.sessions._abandon_outputs()
        with self.sessions.lock:
            self.sessions.histories.pop(self.thread_id, None)
        return self.sessions

    def kept_journals(self, thread_id=None):
        directory = self.store.transcripts.directory_for(thread_id or self.thread_id)
        return sorted((directory / "outputs").glob("journal-*.jsonl")) + sorted(directory.glob("journal-*.preserved.jsonl"))

    def test_a_journal_begins_with_a_checkpoint_and_is_private(self):
        self.stream_text("alpha")
        with self.live_path().open("rb") as live:
            first = json.loads(live.readline())
        self.assertTrue(first["journalCheckpoint"])
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha")
        self.assertEqual(stat.S_IMODE(self.live_path().stat().st_mode), 0o600)

    def test_a_save_mid_turn_retires_the_journal_and_later_frames_start_a_new_one(self):
        self.stream_text("alpha")
        self.save_now()
        self.assertFalse(self.live_path().exists())
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha")
        self.deltas_unsaved("-one", "-two")
        entries = self.journal_entries()
        self.assertTrue(entries[0]["journalCheckpoint"])
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one-two")
        self.assertEqual(self.fresh_read()["turns"][-1]["status"], "inProgress")
        restarted = self.restarted_sessions()
        self.assertEqual(restarted.history_snapshot(self.thread_id)["turns"][-1]["items"][-1]["aggregatedOutput"],
                         "alpha-one-two")

    def test_a_turn_is_shown_once_with_exact_text_after_many_saves_and_frames(self):
        text = ""
        self.stream_text("")
        for index in range(30):
            piece = f"[{index}]"
            text += piece
            if index % 3:
                self.deltas_unsaved(piece)
            else:
                self.delta(piece)
                self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
            self.assertEqual(self.cold_item()["aggregatedOutput"], text)
        turns = self.fresh_read()["turns"]
        self.assertEqual([turn["id"] for turn in turns].count(self.turn_id), 1)

    def test_an_earlier_versions_journal_is_read_and_replaced_without_duplication(self):
        self.stream_text("alpha")
        self.save_now()
        # An earlier version journaled frames without a checkpoint after the rows were saved.
        self.store.transcripts.append_live(self.thread_id, {"method": "item/commandExecution/outputDelta", "params": {
            **self.params, "itemId": "exec-search", "delta": "-one"}})
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one")
        restarted = self.reloaded()
        with patch.object(restarted, "_save_history"):
            restarted._event({"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": "exec-search", "delta": "-two"}})
        self.assertTrue(next(_journal_file_frames(self.live_path()))["journalCheckpoint"])
        # The earlier journal is kept beside the outputs: its frames may hold the only copy of an output.
        self.assertEqual(len(self.kept_journals()), 1)
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one-two")
        self.save_now(restarted)
        self.assertFalse(self.live_path().exists())
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one-two")

    def test_an_earlier_versions_journal_read_into_a_saved_history_is_retired(self):
        earlier = "earlier-thread"
        transcripts = self.store.transcripts
        params = {"threadId": earlier, "turnId": "turn-earlier"}
        transcripts.append_live(earlier, {"method": "item/started", "params": {**params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": ""}}})
        pieces = list(unicode_deltas(120_000))
        for piece in pieces:
            transcripts.append_live(earlier, {"method": "item/commandExecution/outputDelta", "params": {
                **params, "itemId": "exec-search", "delta": piece}})
        turn = transcripts.reconstruct_live_turn(earlier)
        item = next(item for item in turn["items"] if item["id"] == "exec-search")
        self.assertNotIn("storedBytes", item[RETENTION_FIELD])
        turn["status"] = "interrupted"
        transcripts.save_turns(earlier, {"id": earlier, "turns": [turn]})
        complete = "".join(pieces)
        path = published(transcripts.output_path(earlier, "turn-earlier", "exec-search"), complete)
        self.assertEqual(path.read_text(encoding="utf-8"), complete)
        saved = transcripts.read_turn_full(earlier, "turn-earlier")["items"][0]
        self.assertEqual(saved[RETENTION_FIELD]["storedBytes"], path.stat().st_size)
        self.assertFalse(self.live_path(earlier).exists())

    def test_a_large_journal_is_replaced_by_the_turns_changed_since_the_save(self):
        self.stream_text("alpha")
        self.deltas_unsaved("-one")
        with self.sessions.lock:
            mark = self.store.transcripts.live_mark(self.thread_id)
        self.deltas_unsaved("-two")
        with patch("agent_coord.transcript_store.LIVE_ROTATION_BYTES", 1):
            self.sessions.settle_live_journal(self.thread_id, mark)
        self.settled()
        entries = list(_journal_file_frames(self.live_path()))
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0]["journalCheckpoint"])
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one-two")
        self.deltas_unsaved("-three")
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one-two-three")

    def test_a_streaming_turn_journal_holds_a_bounded_number_of_frames_after_saves(self):
        # A cold read replays the frames after the journal's checkpoint; a turn streaming
        # across many saves (a frame always arriving after each save's snapshot) never makes
        # every read replay the whole turn.
        from agent_coord.transcript_store import LIVE_REPLAY_FRAMES
        self.stream_text("alpha")
        expected = "alpha"
        for save in range(6):
            texts = [f"-{save}.{frame}" for frame in range(LIVE_REPLAY_FRAMES)]
            self.deltas_unsaved(*texts)
            with self.sessions.lock:
                mark = self.store.transcripts.live_mark(self.thread_id)
            self.deltas_unsaved(f"-{save}.late")
            expected += "".join(texts) + f"-{save}.late"
            self.sessions.settle_live_journal(self.thread_id, mark)
            self.settled()
            entries = list(_journal_file_frames(self.live_path()))
            self.assertTrue(entries[0]["journalCheckpoint"])
            self.assertEqual(len(entries), 1)  # Replaced: the checkpoint holds every frame.
        self.deltas_unsaved("-tail")
        self.assertEqual(self.cold_item()["aggregatedOutput"], expected + "-tail")

    def test_a_failed_journal_write_starts_a_new_journal_holding_the_turn(self):
        self.stream_text("alpha")
        original = type(self.store.transcripts)._write_live
        failed = []

        def write(journal, fd, data):
            if b"-one" in data and not failed:
                failed.append(data)
                raise OSError(errno.EIO, "injected")
            return original(journal, fd, data)

        with patch.object(type(self.store.transcripts), "_write_live", staticmethod(write)):
            self.deltas_unsaved("-one")
            self.deltas_unsaved("-two")
        self.assertTrue(failed)
        self.assertTrue(self.journal_entries()[0]["journalCheckpoint"])
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one-two")

    def test_a_line_torn_by_a_stopped_process_never_joins_the_next_line(self):
        self.stream_text("alpha")
        self.deltas_unsaved("-one")
        restarted = self.reloaded()
        with self.live_path().open("ab") as live:
            live.write(b'{"method":"item/commandExecution/outputDelta","params":{"del')
        with patch.object(restarted, "_save_history"):
            restarted._event({"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": "exec-search", "delta": "-two"}})
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one-two")

    def test_a_checkpoint_after_a_torn_journal_of_another_process_is_read(self):
        self.stream_text("alpha")
        self.save_now()
        self.assertFalse(self.live_path().exists())
        # A stopped process left a journal not holding this turn, ending inside a line.
        self.live_path().write_bytes(
            b'{"journalCheckpoint":true,"observed_at":1.0,"turns":[]}\n{"method":"item/commandExecution/outp')
        self.reloaded()
        self.deltas_unsaved("-one")
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one")

    def test_a_journal_replaced_while_it_is_read_is_read_again(self):
        self.stream_text("alpha")
        self.deltas_unsaved("-one")
        transcripts = self.store.transcripts
        original, opened = transcripts._open_live, []

        def open_then_replace(thread_id):
            live = original(thread_id)
            opened.append(live)
            if len(opened) == 1:
                with self.sessions.lock:
                    transcripts.rewind_live(thread_id, state=self.sessions._journal_state(thread_id))
                transcripts.drain_live(thread_id)
            return live

        with patch.object(transcripts, "_open_live", side_effect=open_then_replace):
            window = transcripts.read_window(self.thread_id)
        self.assertEqual(len(opened), 2)
        turn = next(turn for turn in window["turns"] if turn["id"] == self.turn_id)
        self.assertEqual(turn["items"][-1]["aggregatedOutput"], "alpha-one")

    def test_a_save_never_commits_ahead_of_the_journal_and_other_conversations_proceed(self):
        self.stream_text("alpha")
        other = self.sessions.create({"name": "Other"})["session"]["thread_id"]
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=other))
        other_turn = self.sessions.send(other, {"message": "Other"})["turn"]["id"]
        stalled, reached, release = self.stall_journal_write("STALLED-DELTA")
        with stalled, patch.object(self.sessions, "_save_history"):
            writer = threading.Thread(target=self.delta, args=("STALLED-DELTA",))
            writer.start()
            self.assertTrue(reached.wait(5))
            started = time.monotonic()
            with self.assertRaises(JournalBusy):
                self.save_now()
            self.assertLess(time.monotonic() - started, 2)
            self.assertNotIn("STALLED", self.cold_item()["aggregatedOutput"])
            # Another conversation's frames and saves never wait for this journal.
            started = time.monotonic()
            self.sessions._event({"method": "item/commandExecution/outputDelta", "params": {
                "threadId": other, "turnId": other_turn, "itemId": "exec-other", "delta": "other"}})
            with self.sessions.lock:
                self.sessions._dirty_history(other)
            list(self.sessions._persist_history(other))
            self.assertLess(time.monotonic() - started, 2)
            release.set()
            writer.join(5)
        self.save_now()
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alphaSTALLED-DELTA")

    def test_an_output_whose_file_cannot_be_written_is_saved_only_after_its_evidence_is_journaled(self):
        self.stream_text("A" * 160_000)
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=self.thread_id))
        corrected = "B" * 80_000 + "CORRECTED-MIDDLE" + "B" * 80_000
        stalled, reached, release = self.stall_journal_write("CORRECTED-MIDDLE")
        with patch.object(self.store.transcripts, "store_output", return_value=None), stalled:
            completion = threading.Thread(target=self.complete, args=(corrected,))
            completion.start()
            self.assertTrue(reached.wait(5))
            with self.assertRaises(JournalBusy):
                self.save_now()
            self.assertEqual(self.cold_item()["status"], "inProgress")
            release.set()
            completion.join(5)
        self.assertEqual(self.evidence_texts().get("exec-search"), corrected)
        self.end_turn("completed")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), corrected)
        item = self.cold_item()
        self.assertEqual(item["status"], "completed")
        self.assertEqual(item[RETENTION_FIELD]["storedSha256"], hashlib.sha256(corrected.encode()).hexdigest())

    def test_a_journal_holding_evidence_is_moved_aside_when_retired(self):
        corrected = "E" * 600_000
        with patch.object(self.store.transcripts, "store_output", return_value=None), \
                patch.object(OutputFile, "_flush_locked", side_effect=OSError(errno.ENOSPC, "full")):
            self.complete(corrected)
            self.end_turn("completed")
            self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.assertFalse(self.live_path().exists())
        kept = self.kept_journals()
        self.assertEqual(len(kept), 1)
        self.assertEqual(self.evidence_texts()["exec-search"], corrected)
        # The kept journal still supplies the output on demand.
        self.sessions.histories.pop(self.thread_id, None)
        record = self.cold_item()[RETENTION_FIELD]
        self.assertEqual(self.store.transcripts.recover_output(
            self.thread_id, self.turn_id, "exec-search", record["characters"],
            hashlib.sha256(corrected.encode()).hexdigest()), len(corrected))

    def test_a_journal_that_cannot_be_moved_aside_is_kept_in_place_and_continued(self):
        with patch.object(self.store.transcripts, "store_output", return_value=None):
            self.complete("F" * 160_000)
        real_rename, real_link = os.rename, os.link

        def refuse(original):
            def refused(source, destination, *args, **kwargs):
                if "journal-" in str(destination):
                    raise OSError(errno.EACCES, "refused")
                return original(source, destination, *args, **kwargs)
            return refused

        with patch("agent_coord.transcript_store.os.rename", side_effect=refuse(real_rename)), \
                patch("agent_coord.transcript_store.os.link", side_effect=refuse(real_link)):
            self.save_now()
        self.assertTrue(self.live_path().exists())
        self.assertEqual(self.kept_journals(), [])
        self.assertEqual(self.evidence_texts()["exec-search"], "F" * 160_000)
        self.deltas_unsaved("tail")
        self.assertIn("tail", self.journal_text())

    def test_journal_recovery_publishes_the_revision_its_record_names_among_several(self):
        first = "R" * 160_018
        second = "R" * 80_000 + "LATER" + "R" * 80_013
        directory = self.store.transcripts.directory_for(self.thread_id) / "outputs"
        directory.mkdir(parents=True, exist_ok=True)
        lines = []
        for text in (first, second):
            for offset in range(0, len(text), 1 << 18):
                lines.append(json.dumps({"journalEvidence": True, "observed_at": 1.0, "turn": self.turn_id,
                                         "item": "exec-search", "characters": len(text), "offset": offset,
                                         "text": text[offset:offset + (1 << 18)]}))
        (directory / f"journal-{time.time_ns()}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        for text, expected in ((first, len(first)), (second, len(second))):
            digest = hashlib.sha256(text.encode()).hexdigest()
            self.assertEqual(self.store.transcripts.recover_output(
                self.thread_id, self.turn_id, "exec-search", len(text), digest), expected)
            path = self.store.transcripts.stored_output_path(self.thread_id, self.turn_id, "exec-search", digest)
            self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_journal_recovery_never_certifies_other_content_of_the_same_length(self):
        directory = self.store.transcripts.directory_for(self.thread_id) / "outputs"
        directory.mkdir(parents=True, exist_ok=True)
        text = "A" * 300_000
        (directory / f"journal-{time.time_ns()}.jsonl").write_text(json.dumps({
            "journalEvidence": True, "observed_at": 1.0, "turn": self.turn_id, "item": "exec-search",
            "characters": len(text), "offset": 0, "text": text}) + "\n", encoding="utf-8")
        other = hashlib.sha256(("B" * 300_000).encode()).hexdigest()
        self.assertIsNone(self.store.transcripts.recover_output(
            self.thread_id, self.turn_id, "exec-search", 300_000, other))

    def test_evidence_parts_must_reach_the_total_they_declare(self):
        directory = self.store.transcripts.directory_for(self.thread_id) / "outputs"
        directory.mkdir(parents=True, exist_ok=True)
        text = "P" * 600_000
        (directory / f"journal-{time.time_ns()}.jsonl").write_text(json.dumps({
            "journalEvidence": True, "observed_at": 1.0, "turn": self.turn_id, "item": "exec-search",
            "characters": len(text), "offset": 0, "text": text[:1 << 18]}) + "\n", encoding="utf-8")
        digest = hashlib.sha256(text.encode()).hexdigest()
        self.assertIsNone(self.store.transcripts.recover_output(
            self.thread_id, self.turn_id, "exec-search", len(text), digest))

    def test_journal_recovery_never_decodes_an_unrelated_long_line_whole(self):
        wanted = "W" * 160_018
        directory = self.store.transcripts.directory_for(self.thread_id) / "outputs"
        directory.mkdir(parents=True, exist_ok=True)
        unrelated = json.dumps({"method": "item/completed", "params": {**self.params, "item": {
            "id": "exec-unrelated", "type": "commandExecution", "aggregatedOutput": "U" * (20 << 20)}}})
        evidence = json.dumps({"journalEvidence": True, "observed_at": 1.0, "turn": self.turn_id,
                               "item": "exec-search", "characters": len(wanted), "offset": 0, "text": wanted})
        (directory / f"journal-{time.time_ns()}.jsonl").write_text(unrelated + "\n" + evidence + "\n",
                                                                   encoding="utf-8")
        del unrelated
        tracemalloc.start()
        try:
            size = self.store.transcripts.recover_output(
                self.thread_id, self.turn_id, "exec-search", len(wanted), hashlib.sha256(wanted.encode()).hexdigest())
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(size, len(wanted))
        self.assertLess(peak, 8 << 20)

    def test_reading_the_display_never_decodes_evidence(self):
        with patch.object(self.store.transcripts, "store_output", return_value=None):
            self.complete("V" * 3_000_000)
        self.assertEqual(len(self.evidence_texts()["exec-search"]), 3_000_000)
        tracemalloc.start()
        try:
            window = self.store.transcripts.read_window(self.thread_id)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertTrue(window["turns"])
        self.assertLess(peak, 4 << 20)

    def test_completed_conversations_hold_no_journal_descriptors(self):
        completed = []
        for index in range(60):
            thread_id = self.sessions.create({"name": f"Done {index}"})["session"]["thread_id"]
            self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread_id))
            turn_id = self.sessions.send(thread_id, {"message": "Run"})["turn"]["id"]
            self.sessions._event({"method": "turn/completed", "params": {"threadId": thread_id, "turn": {
                "id": turn_id, "status": "completed", "items": []}}})
            self.assertTrue(self.sessions.persistence.flush(timeout=5, key=thread_id))
            completed.append(thread_id)
        held = [journal for journal in self.store.transcripts._journals.values() if journal.fd is not None]
        self.assertLessEqual(len(held), 1)  # Only the running conversation of setUp.
        # The operating system's own list also finds a descriptor the store no longer tracks.
        # Only files of the completed conversations are counted: a count of every descriptor in
        # the process also rose and fell with the idle database connections of background threads.
        directories = tuple(os.path.realpath(self.store.transcripts.directory_for(thread_id)) + os.sep
                            for thread_id in completed)
        self.assertEqual([path for path in open_descriptor_paths() if path.startswith(directories)], [])

    def test_closing_the_store_writes_queued_frames_and_keeps_no_descriptor(self):
        self.stream_text("alpha")
        with patch.object(self.store.transcripts, "drain_live", return_value=True):
            self.deltas_unsaved("-queued")
        self.assertNotIn("-queued", self.journal_text())
        self.store.transcripts.close()
        self.assertIn("-queued", self.journal_text())
        self.assertEqual([journal for journal in self.store.transcripts._journals.values()
                          if journal.fd is not None], [])

    def test_frame_evidence_from_a_failed_flush_is_journaled_before_the_frame(self):
        kept = "K" * 300_000
        self.sessions.journal_frame_evidence([(self.turn_id, "tool-1", kept)])
        self.deltas_unsaved("after-evidence")
        lines = self.journal_entries()
        evidence = [index for index, entry in enumerate(lines) if entry.get("journalEvidence")]
        frame = next(index for index, entry in enumerate(lines)
                     if (entry.get("params") or {}).get("delta") == "after-evidence")
        self.assertTrue(evidence)
        self.assertLess(max(evidence), frame)
        self.assertEqual(self.evidence_texts()["tool-1"], kept)

    def test_a_late_completion_of_an_earlier_turn_never_replaces_the_running_turn_on_reopen(self):
        earlier = self.turn_id
        self.end_turn("completed")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        with patch.object(self.sessions, "_save_history"):  # The running turn is only in the journal.
            self.turn_id = self.sessions.send(self.thread_id, {"message": "Next"})["turn"]["id"]
            self.params = {"threadId": self.thread_id, "turnId": self.turn_id}
            self.stream_text("beta")
            with patch.object(self.store.transcripts, "store_output", return_value=None):
                self.sessions._event({"method": "turn/completed", "params": {"threadId": self.thread_id, "turn": {
                    "id": earlier, "status": "completed", "items": [{
                        "id": "exec-late", "type": "commandExecution", "aggregatedOutput": "Z" * 100_000,
                        "status": "completed"}]}}})
        self.assertIn(self.thread_id, self.sessions.active)
        history = self.fresh_read()
        self.assertEqual([turn["id"] for turn in history["turns"]], [earlier, self.turn_id])
        self.assertEqual(history["turns"][-1]["status"], "inProgress")
        self.assertEqual(self.cold_item()["aggregatedOutput"], "beta")

    def test_an_older_refresh_followed_by_a_completion_is_shown_completed(self):
        self.stream_text("X" * 1_000)
        self.save_now()
        with patch.object(self.sessions, "_save_history"):
            self.sessions._event({"method": "item/started", "params": {**self.params, "outputRefresh": True, "item": {
                "id": "exec-search", "type": "commandExecution", "aggregatedOutput": "X" * 90_001,
                "status": "inProgress"}}})
            self.complete("Y" * 91_000)
        item = self.cold_item()
        self.assertEqual(item["status"], "completed")
        self.assertEqual(item[RETENTION_FIELD]["characters"], 91_000)
        self.assertTrue(item["aggregatedOutput"].endswith("Y" * 1_000))

    def test_a_failed_journal_open_fails_the_read(self):
        self.stream_text("alpha")
        self.deltas_unsaved("-one")
        real_open = open

        def failing(path, *args, **kwargs):
            if str(path).endswith("live.jsonl"):
                raise OSError(errno.EIO, "injected")
            return real_open(path, *args, **kwargs)

        with patch("builtins.open", side_effect=failing), self.assertRaises(OSError):
            self.store.transcripts.read_window(self.thread_id)

    def test_a_save_waits_briefly_for_a_journal_write_in_progress(self):
        self.stream_text("alpha")
        stalled, reached, release = self.stall_journal_write("BRIEF-STALL")
        with stalled, patch.object(self.sessions, "_save_history"):
            writer = threading.Thread(target=self.delta, args=("BRIEF-STALL",))
            writer.start()
            self.assertTrue(reached.wait(5))
            transcripts = self.store.transcripts
            original = transcripts.flush_live

            def released(*args, **kwargs):
                release.set()  # While the save waits for the journal writer.
                return original(*args, **kwargs)

            with patch.object(transcripts, "flush_live", side_effect=released):
                self.save_now()  # Within the bounded wait: no retry needed.
            writer.join(5)
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alphaBRIEF-STALL")

    def test_a_late_frame_of_a_saved_turn_keeps_the_rest_of_that_turn(self):
        earlier = self.turn_id
        self.stream_text("first")
        self.end_turn("completed")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        with patch.object(self.sessions, "_save_history"):
            self.turn_id = self.sessions.send(self.thread_id, {"message": "Next"})["turn"]["id"]
            self.params = {"threadId": self.thread_id, "turnId": self.turn_id}
            self.stream_text("beta")
            self.sessions._event({"method": "item/completed", "params": {
                "threadId": self.thread_id, "turnId": earlier, "item": {
                    "id": "exec-late", "type": "commandExecution", "aggregatedOutput": "late", "status": "completed"}}})
        turns = {turn["id"]: turn for turn in self.fresh_read()["turns"]}
        with self.sessions.lock:
            resident = next(turn for turn in self.sessions.histories[self.thread_id]["turns"] if turn["id"] == earlier)
            expected = [item["id"] for item in resident["items"]]
        self.assertIn("exec-search", expected)
        self.assertEqual([item["id"] for item in turns[earlier]["items"]], expected)
        self.assertEqual(turns[self.turn_id]["items"][-1]["aggregatedOutput"], "beta")

    # Round 21: raw content of a turn's first journaled frame, upgrades, failed writes, other
    # processes, reads, and the journal writer.

    def test_the_first_delta_after_a_save_is_downloadable_after_its_file_write_is_lost(self):
        for digest_known in (True, False):
            with self.subTest(digest_known=digest_known):
                self.first_delta_after_a_save(digest_known)

    def first_delta_after_a_save(self, digest_known):
        if not digest_known:
            # A stream whose digest is unknown (as when it resumed after a restart) is published
            # only from where the journal shows it beginning.
            self.end_turn("completed")
            self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
            self.turn_id = self.sessions.send(self.thread_id, {"message": "Again"})["turn"]["id"]
            self.params = {"threadId": self.thread_id, "turnId": self.turn_id}
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        self.save_now()
        self.assertFalse(self.live_path().exists())
        raw = "A" * 80_000 + "FIRST-DELTA-MIDDLE" + "B" * 80_005
        with patch.object(OutputFile, "_flush_locked", side_effect=OSError(errno.EIO, "lost")):
            self.deltas_unsaved(raw)
            self.reloaded()  # As after the process exits: buffered bytes are gone.
        sessions = self.sessions
        sessions._load_history_unlocked(self.thread_id)
        with sessions.lock:
            record = next(item for item in sessions.histories[self.thread_id]["turns"][-1]["items"]
                          if item["id"] == "exec-search")[RETENTION_FIELD]
            self.assertIn("receivedSha256", record)
            if not digest_known:
                record.pop("receivedSha256")
        self.end_turn("interrupted")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), raw)

    def test_an_earlier_versions_journal_holding_the_only_copy_of_an_output_is_kept(self):
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        self.save_now()
        raw = "A" * 80_000 + "EARLIER-ONLY-COPY" + "B" * 80_009
        transcripts = self.store.transcripts
        transcripts.append_live(self.thread_id, {"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        for start in range(0, len(raw), 4096):
            transcripts.append_live(self.thread_id, {"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": "exec-search", "delta": raw[start:start + 4096]}})
        self.reloaded()
        self.deltas_unsaved("-new")
        self.assertTrue(any("EARLIER-ONLY-COPY" in path.read_text(encoding="utf-8") for path in self.kept_journals()))
        self.end_turn("interrupted")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), raw + "-new")

    def test_a_failed_journal_write_is_replaced_before_a_save_commits(self):
        self.stream_text("alpha")
        self.save_now()
        self.deltas_unsaved("-old")
        original, failed = type(self.store.transcripts)._write_live, []

        def once(journal, fd, data):
            if b"-accepted" in data and not failed:
                failed.append(data)
                raise OSError(errno.EIO, "injected")
            return original(journal, fd, data)

        with patch.object(type(self.store.transcripts), "_write_live", staticmethod(once)):
            self.delta("-accepted")
        self.assertTrue(failed)
        # The failure schedules a save, which first writes a new journal of the session's turns.
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.settled()
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-old-accepted")
        saved = next(item for item in self.store.transcripts.read_turn_full(self.thread_id, self.turn_id)["items"]
                     if item["id"] == "exec-search")
        self.assertEqual(saved["aggregatedOutput"], "alpha-old-accepted")
        # Repaired by a new journal, not moved aside: nothing remains carried or failed.
        journal = self.store.transcripts._journals[self.thread_id]
        self.assertIsNone(journal.failed)
        self.assertFalse(journal.carried_lines)

    def test_a_display_snapshot_of_the_streaming_revision_never_rewinds_its_replay(self):
        self.start_command_after_a_save()
        self.deltas_unsaved("A" * 100_000)
        earlier = dict(self.item())  # A display of the revision being streamed.
        self.assertIn(RETENTION_FIELD, earlier)
        self.deltas_unsaved("B" * 20_000)
        with patch.object(self.sessions, "_save_history"):
            self.sessions._event({"method": "item/updated", "params": {**self.params, "item": earlier}})
        self.deltas_unsaved("C")
        expected = bounded_display("A" * 100_000 + "B" * 20_000 + "C")[0]
        self.assertEqual(self.item()["aggregatedOutput"], expected)
        self.assertEqual(self.cold_item()["aggregatedOutput"], expected)

    def test_a_save_never_commits_while_its_new_journal_cannot_be_written(self):
        self.stream_text("alpha")
        self.save_now()
        self.deltas_unsaved("-old")
        transcripts = self.store.transcripts
        original, failed = type(transcripts)._write_live, []

        def failing(journal, fd, data):
            if b"-accepted" in data and len(failed) < 3:
                failed.append(data)  # The frame, the new journal holding it, then its append instead.
                raise OSError(errno.EIO, "injected")
            return original(journal, fd, data)

        with patch.object(type(transcripts), "_write_live", staticmethod(failing)):
            self.deltas_unsaved("-accepted")
            with self.assertRaises(JournalBusy):
                self.save_now()
        self.assertEqual(len(failed), 3)
        self.assertTrue(self.live_path().exists())  # Never moved aside ahead of the rows.
        self.assertNotIn("-accepted", self.store.transcripts.read_turn_full(
            self.thread_id, self.turn_id)["items"][-1]["aggregatedOutput"])
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-old")  # Never a superseded state.
        self.save_retried()  # After the retry delay, as the persistence worker retries.
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-old-accepted")

    def test_a_completed_turn_is_saved_once_its_journal_can_be_written_again(self):
        raw = "H" * 80_000 + "genuine-middle" + "T" * 80_000
        transcripts = self.store.transcripts

        def no_space(journal, fd, data):
            raise OSError(errno.ENOSPC, "no room for the live journal")

        with patch.object(type(transcripts), "_write_live", staticmethod(no_space)):
            self.sessions._event({"method": "turn/completed", "params": {"threadId": self.thread_id, "turn": {
                "id": self.turn_id, "status": "completed", "items": [{
                    "id": "exec-search", "type": "commandExecution", "status": "completed",
                    "aggregatedOutput": raw}]}}})
            self.assertFalse(self.sessions.persistence.flush(timeout=0.5, key=self.thread_id))
        self.assertTrue(self.sessions.persistence.flush(timeout=10, key=self.thread_id))
        self.reloaded()
        saved = self.store.transcripts.read_full_history(self.thread_id)["turns"][-1]
        self.assertEqual(saved["status"], "completed")
        value = next(item for item in saved["items"] if item["id"] == "exec-search")["aggregatedOutput"]
        self.assertEqual((value[:16_384], value[-49_152:]), (raw[:16_384], raw[-49_152:]))

    def save_retried(self, seconds=5.0):
        """Save, retrying while the journal is busy (see JournalBusy), as the persistence worker does."""
        deadline = time.monotonic() + seconds
        while True:
            try:
                self.save_now()
                return
            except JournalBusy:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)

    def other_process(self):
        """A second runtime over the same files, as during a handover."""
        store = CoordinationStore(self.root / "coord.sqlite3")
        other = BrowserSessions(store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(store.transcripts.close)
        self.addCleanup(other.close)
        other.loaded.add(self.thread_id)
        other._load_history_unlocked(self.thread_id)

        def delta(text):
            other._event({"method": "item/commandExecution/outputDelta", "params": {
                **self.params, "itemId": "exec-search", "delta": text}})
        return other, delta

    def test_a_frame_after_another_process_retired_the_journal_is_journaled_again(self):
        self.stream_text("alpha")
        self.save_now()
        self.deltas_unsaved("-early")
        other, other_delta = self.other_process()
        other_delta("-new")
        with other.lock:
            other._dirty_history(self.thread_id)
        list(other._persist_history(self.thread_id))
        other.store.transcripts.drain_live(self.thread_id)
        self.delta("-late")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.settled()
        self.assertIn("-late", self.cold_item()["aggregatedOutput"])
        saved = self.store.transcripts.read_turn_full(self.thread_id, self.turn_id)["items"][-1]
        self.assertIn("-late", saved["aggregatedOutput"])

    def test_a_delayed_retirement_never_removes_another_processs_journal(self):
        self.stream_text("alpha")
        self.save_now()
        self.deltas_unsaved("-early")
        transcripts = self.store.transcripts
        original, ran = transcripts._retire_live, []
        renamed, real_rename = [], os.rename

        def rename(source, destination, *args, **kwargs):
            if len(ran) > 1 and Path(source).name == "live.jsonl":
                renamed.append(source)  # By this process, after the other started its journal.
            return real_rename(source, destination, *args, **kwargs)

        def retire(*args):
            if not ran:
                ran.append(True)
                other, other_delta = self.other_process()
                other_delta("-new")
                with other.lock:
                    other._dirty_history(self.thread_id)
                list(other._persist_history(self.thread_id))
                other.store.transcripts.drain_live(self.thread_id)
                other_delta("-pending")
                ran.append(True)
            return original(*args)

        with patch.object(transcripts, "_retire_live", side_effect=retire), \
                patch("agent_coord.transcript_store.os.rename", side_effect=rename):
            self.save_now()
        self.assertTrue(ran)
        self.assertEqual(renamed, [])  # Never moved away, even briefly.
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-early-new-pending")

    def test_a_read_fails_rather_than_mixing_journals_replaced_during_every_attempt(self):
        self.stream_text("alpha")
        reader_store = CoordinationStore(self.root / "coord.sqlite3")
        self.addCleanup(reader_store.transcripts.close)
        reader = reader_store.transcripts
        read, passes = reader._read_full_history, []

        def replaced(*args):
            passes.append(True)
            result = read(*args)
            with self.sessions.lock:
                self.store.transcripts.rewind_live(self.thread_id, state=self.sessions._journal_state(self.thread_id))
            self.store.transcripts.drain_live(self.thread_id)
            return result

        with patch.object(reader, "_read_full_history", side_effect=replaced), self.assertRaises(JournalBusy) as raised:
            reader.read_full_history(self.thread_id)
        self.assertIn("busy", str(raised.exception))
        self.assertEqual(len(passes), 3)
        self.assertEqual(reader.read_full_history(self.thread_id)["turns"][-1]["items"][-1]["aggregatedOutput"], "alpha")

    def test_a_failed_journal_size_check_fails_the_read(self):
        self.stream_text("alpha")
        with patch.object(type(self.store.transcripts), "_holds_frames",
                          staticmethod(lambda live: (_ for _ in ()).throw(OSError(errno.EIO, "injected")))), \
                self.assertRaises(OSError):
            self.store.transcripts.read_full_history(self.thread_id)

    def test_a_stalled_journal_writer_never_delays_another_conversation(self):
        self.stream_text("alpha")
        other = self.sessions.create({"name": "Independent"})["session"]["thread_id"]
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=other))
        transcripts = self.store.transcripts
        original, reached, release = transcripts._retire_live, threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def stalled(*args):
            reached.set()
            release.wait(10)
            return original(*args)

        with patch.object(transcripts, "_retire_live", side_effect=stalled):
            self.sessions._save_history(self.thread_id)
            self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
            self.assertTrue(reached.wait(5))
            started = time.monotonic()
            self.sessions.send(other, {"message": "Independent input"})
            self.assertTrue(self.sessions.persistence.flush(timeout=5, key=other))
            self.assertLess(time.monotonic() - started, 2)
            release.set()
        self.settled()
        self.assertFalse(self.live_path().exists())

    def test_examining_a_journal_never_holds_the_session_lock(self):
        self.stream_text("alpha")
        self.reloaded()
        held = []
        original = type(self.store.transcripts)._examine_live

        def examine(transcripts, thread_id):
            held.append(self.sessions.lock._is_owned())
            return original(transcripts, thread_id)

        with patch.object(type(self.store.transcripts), "_examine_live", examine):
            self.deltas_unsaved("-one")
        self.assertEqual(held, [False])
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-one")

    def test_an_identifier_inside_an_earlier_transport_frame_is_found_for_recovery(self):
        wanted = "W" * (2 << 20)
        directory = self.store.transcripts.directory_for(self.thread_id) / "outputs"
        directory.mkdir(parents=True, exist_ok=True)
        frame = {"method": "item/completed", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": wanted, "status": "completed"}}}
        (directory / f"journal-{time.time_ns()}.jsonl").write_text(
            json.dumps({"stream": "stdout", "data": json.dumps(frame)}) + "\n", encoding="utf-8")
        self.assertEqual(self.store.transcripts.recover_output(
            self.thread_id, self.turn_id, "exec-search", len(wanted), hashlib.sha256(wanted.encode()).hexdigest()),
            len(wanted))

    def test_journal_recovery_never_decodes_a_long_line_of_another_turn_naming_the_same_item(self):
        wanted = "W" * 160_018
        directory = self.store.transcripts.directory_for(self.thread_id) / "outputs"
        directory.mkdir(parents=True, exist_ok=True)
        other = json.dumps({"method": "item/completed", "params": {"threadId": self.thread_id, "turnId": "other-turn",
                                                                    "item": {"id": "exec-search", "type": "commandExecution",
                                                                             "aggregatedOutput": "U" * (20 << 20)}}})
        evidence = json.dumps({"journalEvidence": True, "observed_at": 1.0, "turn": self.turn_id,
                               "item": "exec-search", "characters": len(wanted), "offset": 0, "text": wanted})
        (directory / f"journal-{time.time_ns()}.jsonl").write_text(other + "\n" + evidence + "\n", encoding="utf-8")
        del other
        tracemalloc.start()
        try:
            size = self.store.transcripts.recover_output(
                self.thread_id, self.turn_id, "exec-search", len(wanted), hashlib.sha256(wanted.encode()).hexdigest())
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(size, len(wanted))
        self.assertLess(peak, 8 << 20)

    def test_journal_recovery_never_decodes_a_long_line_of_the_same_turn_quoting_the_item(self):
        # Another command's output may print JSON naming the item; only a field of the frame
        # itself (or of an earlier version's transport frame) makes the line worth decoding.
        wanted = "W" * 160_018
        directory = self.store.transcripts.directory_for(self.thread_id) / "outputs"
        directory.mkdir(parents=True, exist_ok=True)
        other = json.dumps({"method": "item/completed", "params": {"threadId": self.thread_id, "turnId": self.turn_id,
                                                                    "item": {"id": "other-command", "type": "commandExecution",
                                                                             "aggregatedOutput": "U" * (20 << 20)
                                                                             + json.dumps({"turnId": self.turn_id,
                                                                                           "itemId": "exec-search"})}}})
        evidence = json.dumps({"journalEvidence": True, "observed_at": 1.0, "turn": self.turn_id,
                               "item": "exec-search", "characters": len(wanted), "offset": 0, "text": wanted})
        (directory / f"journal-{time.time_ns()}.jsonl").write_text(other + "\n" + evidence + "\n", encoding="utf-8")
        del other
        tracemalloc.start()
        try:
            size = self.store.transcripts.recover_output(
                self.thread_id, self.turn_id, "exec-search", len(wanted), hashlib.sha256(wanted.encode()).hexdigest())
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(size, len(wanted))
        self.assertLess(peak, 8 << 20)

    # Round 22: unpublished streams, revisions, repairs, earlier versions and bounded waits.

    def test_a_journal_holding_an_unpublished_stream_is_kept_and_recovered_after_exit(self):
        # Characters only this process's unpublished output file holds are lost when it exits;
        # a save never removes the journal holding them.
        marker = "UNPUBLISHED-CENTRE"
        raw = "alpha" + "A" * 61_440 + marker + "B" * 98_304
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        self.save_now()
        self.deltas_unsaved(*[raw[start:start + 4096] for start in range(0, len(raw), 4096)])
        self.save_now()  # Reflects every frame: the journal is retired, and kept.
        self.assertFalse(self.live_path().exists())
        self.assertTrue(any(marker in path.read_text(encoding="utf-8") for path in self.kept_journals()))
        self.reloaded()  # As after the process exits.
        self.sessions._load_history_unlocked(self.thread_id)
        self.end_turn("interrupted")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), raw)

    def test_a_stream_resumed_after_a_restart_is_recovered_across_a_new_journal(self):
        # After a restart the record has no digest; the stream continues in a new output
        # revision, which the deltas and the next journal's checkpoint both name.
        raw = "A" * 70_000 + "FIRST-PROCESS" + "B" * 70_000
        later = "C" * 30_000 + "SECOND-PROCESS" + "D" * 30_000
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        self.save_now()
        self.deltas_unsaved(*[raw[start:start + 4096] for start in range(0, len(raw), 4096)])
        self.reloaded()
        self.sessions._load_history_unlocked(self.thread_id)
        self.deltas_unsaved(*[later[start:start + 4096] for start in range(0, len(later), 4096)])
        with self.sessions.lock:
            mark = self.store.transcripts.live_mark(self.thread_id)
        self.deltas_unsaved("-tail")
        with patch("agent_coord.transcript_store.LIVE_ROTATION_BYTES", 1):
            self.sessions.settle_live_journal(self.thread_id, mark)
        self.settled()
        self.reloaded()
        self.sessions._load_history_unlocked(self.thread_id)
        with self.sessions.lock:
            record = next(item for item in self.sessions.histories[self.thread_id]["turns"][-1]["items"]
                          if item["id"] == "exec-search")[RETENTION_FIELD]
        self.assertNotIn("receivedSha256", record)
        self.end_turn("interrupted")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), raw + later + "-tail")

    def test_a_stream_without_a_digest_is_not_served_past_another_revisions_checkpoint(self):
        transcripts = self.store.transcripts
        self.assertTrue(self.sessions.persistence.flush(timeout=5))
        self.save_now()
        prefix, tail = "X" * 20_000, "Y" * 51_000
        older, current = prefix + "A" * 80_000 + tail, prefix + "B" * 80_000 + tail
        directory = transcripts.directory_for(self.thread_id)
        (directory / "outputs").mkdir(exist_ok=True)

        def checkpoint(item):
            return json.dumps({"journalCheckpoint": True, "turns": [
                {"id": self.turn_id, "status": "inProgress", "items": [item]}]})
        item = {"id": "exec-search", "type": "commandExecution", "status": "inProgress"}
        delta = {"method": "item/commandExecution/outputDelta", "params": {
            **self.params, "itemId": "exec-search", "delta": older[len(prefix):]}}
        (directory / "outputs" / "journal-1.jsonl").write_text(
            checkpoint({**item, "aggregatedOutput": prefix}) + "\n" + json.dumps(delta) + "\n", encoding="utf-8")
        display, record = bounded_display(current)
        self.live_path().write_text(checkpoint({**item, "aggregatedOutput": display, RETENTION_FIELD: record}) + "\n",
                                    encoding="utf-8")
        self.reloaded()
        self.sessions._load_history_unlocked(self.thread_id)
        self.end_turn("interrupted")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.settled()
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        if handle is not None:
            with handle:
                self.assertNotEqual(handle.read(), older.encode())

    def test_a_save_never_commits_before_the_new_journal_repairing_a_failed_write(self):
        self.stream_text("alpha")
        self.save_now()
        self.deltas_unsaved("-prefix")
        transcripts = self.store.transcripts
        original = type(transcripts)._write_live
        entered, fail = threading.Event(), threading.Event()

        def write(journal, fd, data):
            if b"-accepted" in data and not entered.is_set():
                entered.set()  # One failed append; the new journal holding it is written.
                fail.wait(5)
                raise OSError(errno.EIO, "injected")
            return original(journal, fd, data)

        with patch.object(self.sessions, "_save_history"), \
                patch.object(type(transcripts), "_write_live", staticmethod(write)):
            writer = threading.Thread(target=self.delta, args=("-accepted",))
            writer.start()
            self.assertTrue(entered.wait(5))
            with self.sessions.lock:
                snapshot, _ = self.sessions._save_snapshot_locked(self.thread_id)
            fail.set()
            writer.join(5)
            with self.sessions.lock:
                self.sessions._save_snapshot_locked(self.thread_id)  # Queues the new journal.
            rotate, entered_repair, release = transcripts._rotate_live, threading.Event(), threading.Event()

            def delayed(*args, **kwargs):
                entered_repair.set()
                release.wait(5)
                return rotate(*args, **kwargs)

            with patch.object(transcripts, "_rotate_live", side_effect=delayed):
                transcripts.request_drain(self.thread_id)
                self.assertTrue(entered_repair.wait(5))
                with self.assertRaises(JournalBusy):
                    transcripts.save_turns(self.thread_id, snapshot)
                release.set()
                self.settled()
        transcripts.save_turns(self.thread_id, snapshot)
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-prefix-accepted")

    def test_an_earlier_versions_journal_that_cannot_be_renamed_is_never_applied_twice(self):
        self.stream_text("alpha")
        self.save_now()
        transcripts = self.store.transcripts
        transcripts.append_live(self.thread_id, {"method": "item/commandExecution/outputDelta", "params": {
            **self.params, "itemId": "exec-search", "delta": "-old"}})
        self.reloaded()
        self.sessions._load_history_unlocked(self.thread_id)
        original, failures = os.rename, []

        def rename(source, destination, *args, **kwargs):
            if Path(source).name == "live.jsonl" and Path(destination).name.startswith("journal-"):
                failures.append(destination)
                raise OSError(errno.EACCES, "archive unavailable")
            return original(source, destination, *args, **kwargs)

        with patch.object(os, "rename", rename):
            self.save_now()
        self.assertEqual(len(failures), 2)
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-old")
        self.assertTrue(any("-old" in path.read_text(encoding="utf-8") for path in self.kept_journals()))

    def test_outputs_carried_past_failed_writes_hold_only_the_latest_revision(self):
        transcripts = self.store.transcripts
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        with patch.object(transcripts, "store_output", return_value=None), \
                patch.object(transcripts, "_write_live", side_effect=OSError(errno.ENOSPC, "no space")), \
                patch.object(self.sessions, "_save_history"):
            for index in range(6):
                self.complete(f"{index:03d}" + "Z" * (1 << 20))
        carried = list(transcripts._journals[self.thread_id].carried.values())
        self.assertEqual(len(carried), 1)
        self.assertTrue(carried[0][2].startswith("005"))

    def test_a_cold_read_waits_a_bounded_time_for_a_stalled_journal_write(self):
        self.stream_text("alpha")
        self.save_now()
        self.deltas_unsaved("init")
        transcripts = self.store.transcripts
        read, write = transcripts._read_live_once, type(transcripts)._write_live
        replacements, stalled, release = [], threading.Event(), threading.Event()
        writers = []

        def paused(journal, fd, data):
            if b"PAUSED" in data:
                stalled.set()
                release.wait(10)
            return write(journal, fd, data)

        def replaced(thread_id, reader, path):
            def replacing(live):  # The journal is replaced while it is read.
                value = reader(live)
                if threading.current_thread().name == "cold" and len(replacements) < 2:
                    replacements.append(1)
                    self.save_now()
                    self.deltas_unsaved("new")
                    self.settled()
                    if len(replacements) == 2:
                        writer = threading.Thread(target=self.deltas_unsaved, args=("PAUSED",))
                        writers.append(writer)
                        writer.start()
                        self.assertTrue(stalled.wait(5))
                return value
            return read(thread_id, replacing, path)

        outcome = []

        def cold():
            try:
                transcripts.read_window(self.thread_id)
                outcome.append("read")
            except JournalBusy:
                outcome.append("busy")

        with patch.object(transcripts, "_read_live_once", side_effect=replaced), \
                patch.object(type(transcripts), "_write_live", staticmethod(paused)):
            reader = threading.Thread(target=cold, name="cold")
            reader.start()
            reader.join(2)
            finished = not reader.is_alive()
            release.set()
            reader.join(5)
            for writer in writers:
                writer.join(5)
        self.assertTrue(finished)
        self.assertEqual(outcome, ["busy"])

    def test_restores_replay_claude_frames_an_earlier_runtime_applied_after_the_transport_journal(self):
        # After a rollback, an earlier runtime appends its frames to the live journal; the
        # transport journal this version wrote earlier is extended with them, once.
        transcripts = self.store.transcripts
        directory = transcripts.directory_for(self.thread_id)
        directory.mkdir(parents=True, exist_ok=True)

        def frame(sequence, text):
            return {"sequence": sequence, "channel": "claude:" + self.thread_id, "stream": "stdout",
                    "data": json.dumps({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                                                          "delta": {"type": "text_delta", "text": text}}})}
        (directory / "transport.jsonl").write_text("".join(json.dumps(frame(index, f"t{index}")) + "\n"
                                                           for index in (3, 4)), encoding="utf-8")
        (directory / "live.jsonl").write_text("".join(json.dumps(frame(index, f"t{index}")) + "\n"
                                                      for index in (4, 5)), encoding="utf-8")
        for _ in range(2):
            sequences = [entry.get("sequence") for entry in transcripts._transport_frames(self.thread_id)]
            self.assertEqual(sequences, [3, 4, 5])

    def test_a_finished_command_of_a_running_turn_keeps_the_journal_holding_its_only_copy(self):
        # After a restart the completed item's output file is unpublished; a save while the
        # turn still runs never removes the journal holding the stream.
        raw = "A" * 80_000 + "COMMAND-MIDDLE" + "Z" * 80_000
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        self.save_now()
        self.deltas_unsaved(*[raw[start:start + 4096] for start in range(0, len(raw), 4096)])
        self.reloaded()
        self.sessions._load_history_unlocked(self.thread_id)
        self.sessions._event({"method": "item/completed", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "status": "completed", "exitCode": 0}}})
        self.save_now()
        self.assertTrue(any("COMMAND-MIDDLE" in path.read_text(encoding="utf-8") for path in self.kept_journals()))
        self.end_turn("completed")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.settled()
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), raw)

    def test_journal_recovery_never_publishes_an_earlier_revision_restarted_before_the_named_one(self):
        transcripts = self.store.transcripts
        self.assertTrue(self.sessions.persistence.flush(timeout=5))
        self.save_now()
        prefix, tail = "X" * 20_000, "Y" * 51_000
        older, current = prefix + "A" * 80_000 + tail, prefix + "B" * 80_000 + tail
        directory = transcripts.directory_for(self.thread_id)
        (directory / "outputs").mkdir(exist_ok=True)
        item = {"id": "exec-search", "type": "commandExecution", "status": "inProgress"}

        def checkpoint(value):
            return json.dumps({"journalCheckpoint": True, "turns": [
                {"id": self.turn_id, "status": "inProgress", "items": [value]}]})

        def delta(revision, text):
            return json.dumps({"outputRevision": revision, "method": "item/commandExecution/outputDelta",
                               "params": {**self.params, "itemId": "exec-search", "delta": text}})
        restart = json.dumps({"method": "item/started", "params": {**self.params, "item": {
            **item, "aggregatedOutput": None}}})
        (directory / "outputs" / "journal-1.jsonl").write_text("\n".join([
            checkpoint({**item, "aggregatedOutput": prefix}), delta("archived", older[len(prefix):]),
            restart, delta("interrupted", current)]) + "\n", encoding="utf-8")
        display, record = bounded_display(current)
        record["outputRevision"] = "interrupted"
        self.live_path().write_text(checkpoint({**item, "aggregatedOutput": display, RETENTION_FIELD: record}) + "\n",
                                    encoding="utf-8")
        self.reloaded()
        self.sessions._load_history_unlocked(self.thread_id)
        self.end_turn("interrupted")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.settled()
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read(), current.encode())

    def test_a_stream_whose_journal_write_failed_once_is_downloadable_after_exit(self):
        marker = "ORIGINAL-COMMAND-MIDDLE"
        raw = "A" * 80_000 + marker + "B" * 80_000
        transcripts = self.store.transcripts
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        self.save_now()
        original, failed = type(transcripts)._write_live, []

        def once(journal, fd, data):
            if not failed and marker.encode() in data:
                failed.append(data)
                raise OSError(errno.EIO, "injected")
            return original(journal, fd, data)

        with patch.object(type(transcripts), "_write_live", staticmethod(once)):
            self.delta(raw)
            self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
            self.settled()
        self.assertEqual(len(failed), 1)
        self.reloaded()  # As after the process exits: its unpublished output file is not adopted.
        self.sessions._load_history_unlocked(self.thread_id)
        self.end_turn("interrupted")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.settled()
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), raw)

    def test_content_carried_past_failed_writes_is_bounded_across_items(self):
        transcripts = self.store.transcripts
        with patch("agent_coord.transcript_store.LIVE_CARRIED_BYTES", 3 << 20), \
                patch.object(transcripts, "store_output", return_value=None), \
                patch.object(transcripts, "_write_live", side_effect=OSError(errno.ENOSPC, "no space")), \
                patch.object(self.sessions, "_save_history"):
            for index in range(8):
                self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
                    "id": f"command-{index}", "type": "commandExecution", "aggregatedOutput": None,
                    "status": "inProgress"}}})
                self.complete(f"{index:03d}" + "Z" * (1 << 20), f"command-{index}")
            journal = transcripts._journals[self.thread_id]
            held = sum(len(output[2]) for output in journal.carried.values()) \
                + sum(len(line) for line in journal.carried_lines)
        self.assertLessEqual(held, 3 << 20)
        self.assertIn((self.turn_id, "command-7"), journal.carried)

    def test_journal_recovery_finds_an_item_named_with_spaced_json_members(self):
        transcripts = self.store.transcripts
        wanted = "W" * (2 << 20)
        payload = {"method": "item/completed", "params": {"turnId": self.turn_id, "item": {
            "id": "exec-spaced", "type": "commandExecution", "status": "completed", "aggregatedOutput": wanted}}}
        directory = transcripts.directory_for(self.thread_id) / "outputs"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "journal-40.jsonl").write_text(json.dumps({
            "sequence": 20, "stream": "stdout", "data": json.dumps(payload, separators=(",", " : "))}) + "\n",
            encoding="utf-8")
        self.assertTrue(transcripts.recover_output(self.thread_id, self.turn_id, "exec-spaced", len(wanted),
                                                   hashlib.sha256(wanted.encode()).hexdigest()))

    def test_a_torn_transport_journal_line_never_absorbs_an_adopted_frame(self):
        transcripts = self.store.transcripts
        directory = transcripts.directory_for(self.thread_id)
        directory.mkdir(parents=True, exist_ok=True)

        def frame(sequence):
            return json.dumps({"sequence": sequence, "channel": "claude:" + self.thread_id, "stream": "stdout",
                               "data": json.dumps({"type": "stream_event", "event": {
                                   "type": "content_block_delta", "index": 0,
                                   "delta": {"type": "text_delta", "text": f"t{sequence}"}}})})
        (directory / "transport.jsonl").write_text(frame(3) + "\n" + frame(4) + "\n" + frame(5)[:40],
                                                   encoding="utf-8")
        (directory / "live.jsonl").write_text("".join(frame(index) + "\n" for index in (5, 6)), encoding="utf-8")
        for _ in range(2):
            sequences = [entry.get("sequence") for entry in transcripts._transport_frames(self.thread_id)]
            self.assertEqual(sequences, [3, 4, 5, 6])

    def download_after_exit(self, status="interrupted"):
        """The output as served after this process exits and the next ends the turn."""
        self.reloaded()
        self.sessions._load_history_unlocked(self.thread_id)
        self.end_turn(status)
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.settled()
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        if handle is None:
            return None
        with handle:
            return handle.read().decode("utf-8")

    def start_command_after_a_save(self):
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        self.save_now()

    def fail_journal_writes(self, condition):
        """Fail each journal write ``condition`` accepts; the data of each is recorded."""
        transcripts = self.store.transcripts
        original, failed = type(transcripts)._write_live, []

        def write(journal, fd, data):
            if condition(data, failed):
                failed.append(data)
                raise OSError(errno.EIO, "injected")
            return original(journal, fd, data)
        return patch.object(type(transcripts), "_write_live", staticmethod(write)), failed

    def test_a_short_delta_whose_write_failed_is_recovered_once(self):
        # The new journal's checkpoint holds the failed delta; its recovery line is applied
        # before that checkpoint, never after it.
        raw = "before-" + "ORIGINAL-COMMAND-MIDDLE" + "B" * 160_000
        self.start_command_after_a_save()
        self.deltas_unsaved(raw[:7])  # The failed write is an append to this journal.
        faults, failed = self.fail_journal_writes(lambda data, failed: not failed and b"ORIGINAL" in data)
        with faults:
            self.deltas_unsaved(raw[7:30], raw[30:])
        self.assertEqual(len(failed), 1)
        self.assertEqual(self.download_after_exit(), raw)

    def test_outputs_are_recovered_after_many_failed_writes_beside_a_long_message(self):
        # Failed new journals are not carried whole: their checkpoints (holding the long
        # message) never crowd out the frames, and the first marks where the stream begins.
        self.sessions._event({"method": "item/completed", "params": {**self.params, "item": {
            "id": "earlier-message", "type": "agentMessage", "text": "Q" * (1 << 20)}}})
        self.start_command_after_a_save()
        first = "A" * 80_000 + "ORIGINAL-COMMAND-MIDDLE" + "A" * 80_000
        raw = first + "C" * 12_000 + "B" * 70_000
        faults, failed = self.fail_journal_writes(lambda data, failed: len(failed) < 13)
        # Below the long message: only the checkpoint's output items are carried.
        with faults, patch("agent_coord.transcript_store.LIVE_CARRIED_BYTES", 1 << 20):
            self.deltas_unsaved(first, *["C" * 1000] * 12)
            carried = self.store.transcripts._journals[self.thread_id].carried_lines
            self.assertLess(sum(len(line) for line in carried), 2 << 20)
            self.deltas_unsaved("B" * 70_000)
        self.save_retried()  # As when the turn ends: a save may always start a new journal.
        self.assertEqual(self.download_after_exit(), raw)

    def test_retries_of_a_failing_journal_fail_on_the_checkpoint_without_rewriting_carried_frames(self):
        self.start_command_after_a_save()
        faults, failed = self.fail_journal_writes(lambda data, failed: True)
        with faults:
            self.deltas_unsaved(*["abc"] * 300)
        self.assertLess(len(failed), 40)  # Retried as the carried bytes double,
        self.assertLess(max(len(data) for data in failed), 8192)  # each failing on its checkpoint.

    def test_a_rotation_that_failed_after_archiving_the_journal_is_recovered_once(self):
        transcripts = self.store.transcripts
        self.start_command_after_a_save()
        self.deltas_unsaved("alpha" + "P" * 150_000)
        self.save_now()
        self.deltas_unsaved("beta")  # A journal beginning with the item shortened.
        with self.sessions.lock:
            snapshot, _ = self.sessions._save_snapshot_locked(self.thread_id)
        chunks = ["A" * 262_144] * 20 + ["ROTATION-ONLY-CENTRE"] + ["B" * 262_144] * 16
        self.deltas_unsaved(*chunks)
        live, original, missed = self.live_path(), os.replace, []

        def replace_once(source, destination, *args, **kwargs):
            if not missed and Path(destination) == live and str(source).endswith(".new"):
                missed.append(source)
                raise OSError(errno.EIO, "injected")
            return original(source, destination, *args, **kwargs)

        # The second name the failed replacement made cannot be removed either.
        with patch.object(os, "replace", replace_once), \
                patch.object(type(transcripts), "_remove_link", staticmethod(lambda link, live: None)):
            transcripts.save_turns(self.thread_id, snapshot)
            self.settled()
        self.deltas_unsaved("final")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.settled()
        self.assertEqual(len(missed), 1)
        self.assertEqual(self.download_after_exit(), "alpha" + "P" * 150_000 + "beta" + "".join(chunks) + "final")

    def test_journal_recovery_begins_a_stream_at_a_checkpoint_holding_its_output_exactly(self):
        # A checkpoint holding the item exactly replaces the stream being recovered: there
        # the item's output is that value, not an earlier same-length revision.
        transcripts = self.store.transcripts
        self.save_now()
        first, second = "H" * 16_500 + "A" * 4000, "H" * 16_500 + "B" * 4000
        suffix = "C" * 85_000 + "Y" * 51_000
        directory = transcripts.directory_for(self.thread_id)
        (directory / "outputs").mkdir(exist_ok=True)
        item = {"id": "exec-search", "type": "commandExecution", "status": "inProgress"}

        def checkpoint(value):
            return json.dumps({"journalCheckpoint": True, "turns": [
                {"id": self.turn_id, "status": "inProgress", "items": [value]}]}) + "\n"

        def delta(text, revision):
            return json.dumps({"outputRevision": revision, "method": "item/commandExecution/outputDelta",
                               "params": {**self.params, "itemId": "exec-search", "delta": text}}) + "\n"
        (directory / "outputs" / "journal-1.jsonl").write_text(
            checkpoint({**item, "aggregatedOutput": ""}) + delta(first, "old"), encoding="utf-8")
        (directory / "outputs" / "journal-2.jsonl").write_text(
            checkpoint({**item, "aggregatedOutput": second}) + delta(suffix, "new"), encoding="utf-8")
        display, record = bounded_display(second + suffix)
        record["outputRevision"] = "new"
        self.live_path().write_text(checkpoint({**item, "aggregatedOutput": display, RETENTION_FIELD: record}),
                                    encoding="utf-8")
        self.assertEqual(self.download_after_exit(), second + suffix)

    def test_journal_recovery_without_a_digest_never_publishes_a_stream_a_later_start_replaced(self):
        transcripts = self.store.transcripts
        self.save_now()
        older, current = "H" * 16_500 + "A" * 140_000, "H" * 16_500 + "B" * 140_000
        directory = transcripts.directory_for(self.thread_id)
        (directory / "outputs").mkdir(exist_ok=True)
        item = {"id": "exec-search", "type": "commandExecution", "status": "inProgress"}
        lines = [{"journalCheckpoint": True, "turns": [
                     {"id": self.turn_id, "status": "inProgress", "items": [{**item, "aggregatedOutput": ""}]}]},
                 {"method": "item/commandExecution/outputDelta", "params": {
                     **self.params, "itemId": "exec-search", "delta": older}},
                 {"method": "item/started", "params": {**self.params, "item": {**item, "aggregatedOutput": None}}},
                 {"method": "item/commandExecution/outputDelta", "params": {
                     **self.params, "itemId": "exec-search", "delta": current}}]
        (directory / "outputs" / "journal-1.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
        display, record = bounded_display(current)  # An earlier version's record: no revision.
        self.live_path().write_text(json.dumps({"journalCheckpoint": True, "turns": [{
            "id": self.turn_id, "status": "inProgress",
            "items": [{**item, "aggregatedOutput": display, RETENTION_FIELD: record}]}]}) + "\n", encoding="utf-8")
        self.assertIn(self.download_after_exit(), (None, current))

    def test_reading_a_repaired_journal_never_decodes_its_recovery_lines(self):
        self.start_command_after_a_save()
        faults, failed = self.fail_journal_writes(lambda data, failed: not failed and b"ORIGINAL" in data)
        with faults:
            self.deltas_unsaved("ORIGINAL" + "B" * (4 << 20), "x")
        self.assertEqual(len(failed), 1)
        self.assertTrue(any(line.startswith(b'{"journalRecovery"')
                            for line in self.live_path().read_bytes().splitlines()))
        tracemalloc.start()
        try:
            self.fresh_read()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 2 << 20)

    def test_a_complete_frame_torn_only_by_its_newline_is_not_adopted_twice(self):
        transcripts = self.store.transcripts
        directory = transcripts.directory_for(self.thread_id)
        directory.mkdir(parents=True, exist_ok=True)

        def frame(sequence):
            return json.dumps({"sequence": sequence, "channel": "claude:" + self.thread_id, "stream": "stdout",
                               "data": json.dumps({"type": "stream_event", "event": {
                                   "type": "content_block_delta", "index": 0,
                                   "delta": {"type": "text_delta", "text": f"t{sequence}"}}})})
        (directory / "transport.jsonl").write_text(frame(4) + "\n" + frame(5), encoding="utf-8")
        (directory / "live.jsonl").write_text("".join(frame(index) + "\n" for index in (5, 6)), encoding="utf-8")
        for _ in range(2):
            sequences = [entry.get("sequence") for entry in transcripts._transport_frames(self.thread_id)]
            self.assertEqual(sequences, [4, 5, 6])

    def test_a_late_completion_whose_file_write_failed_is_downloadable_from_its_evidence(self):
        # The entry's checkpoint (the earlier turn before the frame) precedes its evidence.
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": "short", "status": "inProgress"}}})
        self.end_turn("completed")
        self.save_now()
        raw = "a" * 80_000 + "rare-middle" + "z" * 80_000
        with patch.object(self.sessions, "_save_history"):
            self.sessions._event({"method": "turn/started", "params": {"threadId": self.thread_id, "turn": {
                "id": self.turn_id + "-next", "status": "inProgress", "items": []}}})
            with patch.object(self.store.transcripts, "store_output", return_value=None):
                self.complete(raw)
            self.settled()
        self.save_now()
        self.reloaded()
        self.sessions._load_history_unlocked(self.thread_id)
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), raw)

    def two_revision_journals(self):
        """Archived journals of an output corrected by a same-length revision; the record names the second."""
        transcripts = self.store.transcripts
        self.save_now()
        first, second = "H" * 16_500 + "A" * 4000, "H" * 16_500 + "B" * 4000
        suffix = "C" * 85_000 + "Y" * 51_000
        directory = transcripts.directory_for(self.thread_id)
        (directory / "outputs").mkdir(exist_ok=True)
        item = {"id": "exec-search", "type": "commandExecution", "status": "inProgress"}

        def checkpoint(value):
            return json.dumps({"journalCheckpoint": True, "turns": [
                {"id": self.turn_id, "status": "inProgress", "items": [value]}]}) + "\n"

        def delta(text, revision):
            return json.dumps({"outputRevision": revision, "method": "item/commandExecution/outputDelta",
                               "params": {**self.params, "itemId": "exec-search", "delta": text}}) + "\n"
        (directory / "outputs" / "journal-1.jsonl").write_text(
            checkpoint({**item, "aggregatedOutput": ""}) + delta(first, "old"), encoding="utf-8")
        # The corrected start alone in one journal: without it the old start joins the suffix.
        (directory / "outputs" / "journal-2.jsonl").write_text(
            checkpoint({**item, "aggregatedOutput": second}), encoding="utf-8")
        (directory / "outputs" / "journal-3.jsonl").write_text(delta(suffix, "new"), encoding="utf-8")
        display, record = bounded_display(second + suffix)
        record["outputRevision"] = "new"
        self.live_path().write_text(checkpoint({**item, "aggregatedOutput": display, RETENTION_FIELD: record}),
                                    encoding="utf-8")
        return directory / "outputs" / "journal-2.jsonl", second + suffix

    def test_journal_recovery_reads_a_correction_alone_in_its_journal(self):
        _, expected = self.two_revision_journals()
        self.assertEqual(self.download_after_exit(), expected)

    def test_journal_recovery_publishes_nothing_when_a_journal_cannot_be_read(self):
        unreadable, _ = self.two_revision_journals()
        original, failures = open, []

        def failing_open(path, *args, **kwargs):
            if Path(path) == unreadable:
                failures.append(path)
                raise OSError(errno.EIO, "injected")
            return original(path, *args, **kwargs)

        with patch("builtins.open", failing_open):
            # Read again by each request: unavailable while the journal cannot be read.
            self.assertIsNone(self.download_after_exit())
        self.assertGreaterEqual(len(failures), 2)

    def test_a_revision_whose_recovery_failed_once_is_served_by_a_later_request(self):
        unreadable, expected = self.two_revision_journals()
        original, failures = open, []

        def failing_once(path, *args, **kwargs):
            if Path(path) == unreadable and not failures:
                failures.append(path)
                raise OSError(errno.EIO, "injected")
            return original(path, *args, **kwargs)

        self.reloaded()
        self.sessions._load_history_unlocked(self.thread_id)
        with patch("builtins.open", failing_once):
            self.end_turn("interrupted")
            self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
            self.settled()
        self.assertEqual(len(failures), 1)
        record = self.cold_item()[RETENTION_FIELD]
        self.assertNotIn("contentSha256", record)
        self.assertNotIn("receivedSha256", record)
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), expected)

    def test_journal_recovery_publishes_nothing_when_a_journal_cannot_be_examined(self):
        unreadable, _ = self.two_revision_journals()
        original = os.stat

        def failing_stat(path, *args, **kwargs):
            if Path(path) == unreadable:
                raise OSError(errno.EIO, "injected")
            return original(path, *args, **kwargs)

        with patch.object(os, "stat", failing_stat):
            self.assertEqual(self.store.transcripts._write_journal_outputs(
                self.thread_id, {(self.turn_id, "exec-search"): (156_500, None, "new")}), {})

    def test_journals_moved_aside_while_recovery_reads_them_are_read_again(self):
        transcripts = self.store.transcripts
        raw = "A" * 80_000 + "genuine-middle" + "B" * 80_000
        with patch.object(self.sessions, "_save_history"), \
                patch.object(transcripts, "store_output", return_value=None):
            self.stream_text("")
            self.complete(raw)
            self.settled()
        listing, retired = transcripts._journal_listing, []

        def retired_after_listing(thread_id):
            found = listing(thread_id)
            if not retired:
                retired.append(True)
                self.save_now()  # The live journal is moved aside before it is opened.
            return found

        with patch.object(transcripts, "_journal_listing", retired_after_listing):
            handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertTrue(retired)
        self.assertFalse(self.live_path().exists())
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), raw)

    @contextlib.contextmanager
    def reused_inode_numbers(self, before_stat=None):
        """os.stat and os.fstat as on a file system that gives a new file the inode number of
        one freed just before (as Linux does; APFS does not). Yields ``replace(action)``: it
        runs ``action``, which replaces the live journal; when the journal replaced is then
        neither open nor linked anywhere, its replacement reports the freed number.
        ``before_stat(path, caller, replace)`` runs before each os.stat."""
        real_stat, real_fstat = os.stat, os.fstat
        live, directory = self.live_path(), self.store.transcripts.directory_for(self.thread_id)
        aliases = {}

        def identity(status):
            return status.st_dev, status.st_ino

        def allocated(target):
            for name in os.listdir("/dev/fd"):
                try:
                    if identity(real_fstat(int(name))) == target:
                        return True
                except (OSError, ValueError):
                    pass
            return any(identity(real_stat(path)) == target for path in directory.rglob("*") if path.is_file())

        def aliased(status):
            alias = aliases.get(identity(status))
            if alias is None:
                return status
            values = list(status)
            values[1], values[2] = alias[1], alias[0]
            return os.stat_result(values)

        def replace(action):
            previous = identity(real_stat(live))
            action()
            current = identity(real_stat(live))
            if current != previous and not allocated(previous):
                aliases[current] = previous
            return current != previous

        def examined(path, *args, **kwargs):
            if before_stat is not None:
                before_stat(path, sys._getframe(1).f_code.co_name, replace)
            return aliased(real_stat(path, *args, **kwargs))

        with patch.object(os, "stat", examined), patch.object(os, "fstat", lambda fd: aliased(real_fstat(fd))):
            yield replace

    def test_a_journal_replaced_after_a_cold_read_reads_it_is_read_again_even_if_its_inode_number_is_reused(self):
        # The live journal's path is examined while the journal read is open, so a
        # replacement cannot take the read journal's inode number and be mistaken for it.
        self.stream_text("alpha")
        self.save_now()
        self.deltas_unsaved("-init")
        self.settled()
        replaced = []

        def replacement():
            self.save_now()  # Retires the journal read; the rows now hold alpha-init.
            self.deltas_unsaved("-zebra")
            self.settled()

        def after_the_read(path, caller, replace):
            if not replaced and threading.current_thread().name == "cold" and Path(path) == self.live_path() \
                    and caller in {"_with_live", "_read_live_once"}:
                replaced.append(replace(replacement))

        result = {}
        with self.reused_inode_numbers(after_the_read):
            reader = threading.Thread(target=lambda: result.update(item=self.cold_item()), name="cold")
            reader.start()
            reader.join(10)
        self.assertEqual(replaced, [True])
        self.assertEqual(result["item"]["aggregatedOutput"], "alpha-init-zebra")

    def test_journals_replaced_after_recovery_reads_them_are_read_again_even_if_inode_numbers_are_reused(self):
        transcripts = self.store.transcripts
        raw = "A" * 80_000 + "genuine-middle" + "B" * 80_000
        with patch.object(self.sessions, "_save_history"), \
                patch.object(transcripts, "store_output", return_value=None):
            self.stream_text("")
            self.complete(raw)
            self.settled()
        self.reloaded()  # As the next process: no journal writer holds the live journal open.
        live, listing, listings, replaced = self.live_path(), transcripts._journal_listing, [], []

        def rewritten():
            live.with_name("live.copy").write_bytes(live.read_bytes())
            os.replace(live.with_name("live.copy"), live)

        with self.reused_inode_numbers() as replace:
            def listed(thread_id):
                listings.append(thread_id)
                if len(listings) == 2:  # Compared again after the journals were read.
                    replaced.append(replace(rewritten))
                return listing(thread_id)

            with patch.object(transcripts, "_journal_listing", listed):
                handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertEqual(replaced, [True])
        self.assertGreater(len(listings), 2)  # The replacement was noticed and the journals read again.
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), raw)

    def test_a_journal_replaced_between_listing_and_reading_is_read_again(self):
        _, expected = self.two_revision_journals()
        transcripts = self.store.transcripts
        live, outputs = self.live_path(), transcripts.directory_for(self.thread_id) / "outputs"
        # The live journal holds the corrected start and the rest; the journal replacing it,
        # the checkpoint reflecting them.
        checkpoint = live.read_bytes()
        live.write_bytes((outputs / "journal-2.jsonl").read_bytes() + (outputs / "journal-3.jsonl").read_bytes())
        (outputs / "journal-2.jsonl").unlink()
        (outputs / "journal-3.jsonl").unlink()
        listing, replaced = transcripts._journal_listing, []

        def replaced_after_listing(thread_id):
            found = listing(thread_id)
            if not replaced and outputs.exists():
                replaced.append(True)  # Rotated: its frames moved aside, a new journal in place.
                os.link(live, outputs / "journal-4.jsonl")
                live.with_name("live.copy").write_bytes(checkpoint)
                os.replace(live.with_name("live.copy"), live)
            return found

        wanted = {(self.turn_id, "exec-search"): (len(expected), hashlib.sha256(expected.encode()).hexdigest(), "new")}
        with patch.object(transcripts, "_journal_listing", replaced_after_listing):
            # Recovered by the same request: no later download is needed to find the moved frames.
            self.assertIn((self.turn_id, "exec-search"), transcripts._write_journal_outputs(self.thread_id, wanted))
        self.assertTrue(replaced)
        self.assertEqual(self.download_after_exit(), expected)

    def test_journals_moved_aside_are_numbered_in_order_when_the_clock_goes_back(self):
        transcripts = self.store.transcripts
        directory = transcripts.directory_for(self.thread_id)
        stamps = []
        for now in (5_000, 4_000, 3_000):
            with patch.object(time, "time_ns", return_value=now):
                stamps.append(transcripts._archive_stamp(directory))
        self.assertEqual(stamps, sorted(set(stamps)))

    def test_a_digest_free_record_is_never_certified_by_another_revisions_stream(self):
        transcripts = self.store.transcripts
        self.save_now()
        raw = "X" * 170_000
        directory = transcripts.directory_for(self.thread_id) / "outputs"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "journal-1.jsonl").write_text(json.dumps({"journalCheckpoint": True, "turns": [{
            "id": self.turn_id, "items": [{"id": "exec-search", "type": "commandExecution",
                                           "aggregatedOutput": "", "status": "inProgress"}]}]}) + "\n"
            + json.dumps({"method": "item/commandExecution/outputDelta", "outputRevision": "prior", "params": {
                **self.params, "itemId": "exec-search", "delta": raw}}) + "\n", encoding="utf-8")
        self.assertEqual(transcripts._write_journal_outputs(
            self.thread_id, {(self.turn_id, "exec-search"): (len(raw), None, "resumed")}), {})

    def test_a_new_journal_that_cannot_be_put_in_place_is_retried_with_bounded_work(self):
        self.start_command_after_a_save()
        original, replaced, written = os.replace, [], []
        live = self.live_path()

        def failing_replace(source, destination, *args, **kwargs):
            if Path(destination) == live:
                replaced.append(source)
                raise OSError(errno.EIO, "injected")
            return original(source, destination, *args, **kwargs)
        write = type(self.store.transcripts)._write_live

        def counted(journal, fd, data):
            written.append(len(data))
            return write(journal, fd, data)

        with patch.object(os, "replace", failing_replace), \
                patch.object(type(self.store.transcripts), "_write_live", staticmethod(counted)):
            self.deltas_unsaved(*["abc"] * 400)
        self.assertLess(len(replaced), 20)
        self.assertLess(sum(written), 400 * 2048)

    def test_failed_new_journals_leave_no_further_names_of_the_journal(self):
        self.start_command_after_a_save()
        self.deltas_unsaved("A" * 100_000)
        faults, failed = self.fail_journal_writes(lambda data, failed: len(failed) < 50)
        with faults, patch.object(self.store.transcripts, "_file_holds_evidence", return_value=True):
            self.deltas_unsaved(*["x"] * 50)
        self.assertLessEqual(len(self.kept_journals()), 1)
        self.assertEqual(os.stat(self.live_path()).st_nlink, 1 + len(self.kept_journals()))

    def test_new_journals_staged_by_stopped_processes_are_removed(self):
        directory = self.store.transcripts.directory_for(self.thread_id)
        directory.mkdir(parents=True, exist_ok=True)
        stopped = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                                 capture_output=True, text=True, check=True).stdout.strip()
        abandoned = directory / f"live.jsonl.{stopped}.abc.new"
        own = directory / f"live.jsonl.{os.getpid()}.def.new"
        abandoned.write_bytes(b"x")
        own.write_bytes(b"y")
        self.store.transcripts._examine_live(self.thread_id)
        self.assertFalse(abandoned.exists())
        self.assertTrue(own.exists())

    def test_journal_recovery_publishes_nothing_when_the_kept_journals_cannot_be_listed(self):
        _, expected = self.two_revision_journals()
        directory = self.store.transcripts.directory_for(self.thread_id)
        outputs = directory / "outputs"
        # The old start and the suffix are preserved beside the live journal; the corrected
        # start alone is in the directory that cannot be listed.
        (outputs / "journal-1.jsonl").rename(directory / "journal-1.preserved.jsonl")
        (outputs / "journal-3.jsonl").rename(directory / "journal-3.preserved.jsonl")
        wanted = {(self.turn_id, "exec-search"): (len(expected), None, "new")}
        outputs.chmod(0o300)  # Writable and searchable, not listable.
        self.addCleanup(outputs.chmod, 0o700)
        self.assertEqual(self.store.transcripts._write_journal_outputs(self.thread_id, wanted), {})
        outputs.chmod(0o700)
        self.assertIn((self.turn_id, "exec-search"),
                      self.store.transcripts._write_journal_outputs(self.thread_id, wanted))

    def test_a_new_journal_holding_only_a_checkpoint_begins_with_it(self):
        # A repair queued by a save holds no frame: its checkpoint still comes first, so
        # readers know the journal's format.
        self.stream_text("alpha")
        self.save_now()
        with patch.object(self.sessions, "_save_history"), \
                patch.object(self.store.transcripts, "_write_live", side_effect=OSError(errno.EIO, "injected")):
            self.delta("-accepted")
        with self.sessions.lock:
            snapshot, _ = self.sessions._save_snapshot_locked(self.thread_id)
        self.store.transcripts.prepare_turns_write(self.thread_id, snapshot)  # The process stops before committing.
        self.assertTrue(self.live_path().read_bytes().startswith(b'{"journalCheckpoint"'))
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-accepted")

    def test_a_single_failed_replacement_is_retried_by_the_next_frame(self):
        self.start_command_after_a_save()
        live, original, failures = self.live_path(), os.replace, []

        def fail_once(source, destination, *args, **kwargs):
            if Path(destination) == live and not failures:
                failures.append(source)
                raise OSError(errno.EIO, "injected")
            return original(source, destination, *args, **kwargs)

        with patch.object(os, "replace", fail_once):
            self.deltas_unsaved("X" * 160_000)
        self.deltas_unsaved(*["abc"] * 10)  # No save follows: the frames alone repair it.
        self.assertEqual(len(failures), 1)
        self.assertTrue(live.exists())
        self.assertFalse(self.store.transcripts._journals[self.thread_id].carried_lines)
        self.assertEqual(self.download_after_exit(), "X" * 160_000 + "abc" * 10)

    def test_a_partly_appended_repair_is_removed_before_it_is_retried(self):
        self.start_command_after_a_save()
        self.deltas_unsaved("P" * 160_000)
        self.save_now()
        self.deltas_unsaved("base")
        transcripts, errors = self.store.transcripts, []
        write, link = type(transcripts)._write_live, os.link

        def fail(journal, fd, data):
            if data.startswith(b'{"method"') and ((not errors and b"accepted-A" in data)
                                                 or (errors == ["A"] and b"accepted-B" in data)):
                errors.append("A" if not errors else "B")
                raise OSError(errno.ENOSPC, "injected")
            return write(journal, fd, data)

        def no_link(source, destination, *args, **kwargs):
            if errors == ["A"] and Path(source).name == "live.jsonl":
                raise OSError(errno.ENOSPC, "injected")  # The repair is appended in place.
            return link(source, destination, *args, **kwargs)

        with patch.object(type(transcripts), "_write_live", staticmethod(fail)), patch.object(os, "link", no_link):
            self.deltas_unsaved("accepted-A", "accepted-B", "final")
        self.assertEqual(errors, ["A", "B"])
        copies = [json.loads(line).get("frame", {}).get("params", {}).get("delta")
                  for path in transcripts._journal_files(self.thread_id)
                  for line in path.read_bytes().splitlines() if line.startswith(b'{"journalRecovery"')]
        self.assertEqual(copies.count("accepted-A"), 1)
        self.assertEqual(self.download_after_exit(), "P" * 160_000 + "base" + "accepted-A" + "accepted-B" + "final")

    def test_retries_failing_after_the_checkpoint_do_bounded_work(self):
        self.start_command_after_a_save()
        transcripts, written = self.store.transcripts, []
        write = type(transcripts)._write_live

        def fail_frames(journal, fd, data):
            written.append(len(data))
            if data.startswith(b'{"method"'):
                raise OSError(errno.ENOSPC, "injected")  # Each new journal fails on its last piece.
            return write(journal, fd, data)

        with patch.object(type(transcripts), "_write_live", staticmethod(fail_frames)):
            self.deltas_unsaved(*["abc"] * 400)
        self.assertLess(len(written), 4 * 400)
        self.assertLess(sum(written), 400 * 2048)

    def test_finished_commands_never_crowd_the_start_of_a_stream_out_of_carried_content(self):
        earlier = [{"id": f"earlier-{index}", "type": "commandExecution", "status": "completed",
                    "aggregatedOutput": "E" * 65_535} for index in range(20)]
        self.sessions._event({"method": "turn/started", "params": {"threadId": self.thread_id, "turn": {
            "id": self.turn_id, "status": "inProgress", "items": earlier}}})
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": "start", "status": "inProgress"}}})
        self.save_now()  # The start is held only by the saved turn and the next checkpoint.
        self.assertFalse(self.live_path().exists())
        raw = "start" + "M" * 160_000 + "N" * 70_023
        faults, failed = self.fail_journal_writes(lambda data, failed: not failed)
        with faults, patch("agent_coord.transcript_store.LIVE_CARRIED_BYTES", 1 << 20):
            self.deltas_unsaved(raw[5:160_005])
            self.deltas_unsaved(raw[160_005:])
        self.assertEqual(len(failed), 1)
        self.assertEqual(self.download_after_exit(), raw)

    def test_carried_outputs_are_bounded_by_the_memory_their_text_holds(self):
        transcripts = self.store.transcripts
        with patch("agent_coord.transcript_store.LIVE_CARRIED_BYTES", 8 << 20), \
                patch.object(transcripts, "store_output", return_value=None), \
                patch.object(transcripts, "_write_live", side_effect=OSError(errno.ENOSPC, "no space")), \
                patch.object(self.sessions, "_save_history"):
            for index in range(5):
                self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
                    "id": f"wide-{index}", "type": "commandExecution", "aggregatedOutput": None,
                    "status": "inProgress"}}})
                self.complete("\U0001F600" * 1_000_000, f"wide-{index}")  # 4 bytes a character in memory.
            journal = transcripts._journals[self.thread_id]
            held = sum(sys.getsizeof(output[2]) for output in journal.carried.values())
        self.assertLessEqual(held, 8 << 20)

    def test_new_journal_staging_that_cannot_be_created_leaves_no_further_names(self):
        self.start_command_after_a_save()
        self.deltas_unsaved("A" * 100_000)
        original_open, attempts = os.open, []

        def no_staging(path, *args, **kwargs):
            if str(path).endswith(".new") and len(attempts) < 20:
                attempts.append(path)
                raise OSError(errno.ENOSPC, "injected")
            return original_open(path, *args, **kwargs)

        faults, failed = self.fail_journal_writes(lambda data, failed: not failed)
        with faults, patch.object(os, "open", no_staging), \
                patch.object(self.store.transcripts, "_file_holds_evidence", return_value=True):
            self.deltas_unsaved(*["x"] * 20)
        self.assertGreater(len(attempts), 1)
        self.assertLessEqual(len(self.kept_journals()), 1)

    def test_a_stream_whose_recovery_failed_once_is_served_by_its_received_digest(self):
        self.start_command_after_a_save()
        raw = "A" * 80_000 + "RECOVERED-LATER" + "B" * 80_005
        with patch.object(OutputFile, "_flush_locked", side_effect=OSError(errno.EIO, "lost")):
            self.deltas_unsaved(raw)
            self.reloaded()  # As after the process exits: buffered bytes are gone.
        self.sessions._load_history_unlocked(self.thread_id)
        transcripts, original, failures = self.store.transcripts, self.store.transcripts._write_journal_outputs, []

        def fail_once(*args, **kwargs):
            if not failures:
                failures.append(args)
                return {}  # One transient archive error: nothing is published.
            return original(*args, **kwargs)

        with patch.object(transcripts, "_write_journal_outputs", fail_once):
            self.end_turn("interrupted")
            self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
            self.settled()
            self.assertEqual(len(failures), 1)
            record = self.cold_item()[RETENTION_FIELD]
            self.assertNotIn("contentSha256", record)
            self.assertIn("receivedSha256", record)
            with self.sessions.lock:  # Only the digest identifies it (as in records naming no revision).
                self.item()[RETENTION_FIELD].pop("outputRevision", None)
            handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), raw)

    def test_a_snapshot_without_output_restarts_a_streamed_output(self):
        self.start_command_after_a_save()
        self.delta("A" * 90_000)
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        self.delta("B" * 90_000)
        self.end_turn("interrupted")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.settled()
        self.assertEqual(self.item()[RETENTION_FIELD]["characters"], 90_000)
        self.assertTrue(self.item()["aggregatedOutput"].startswith("B"))
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read(), b"B" * 90_000)

    def test_a_snapshot_correcting_a_streamed_output_is_replayed_as_when_live(self):
        self.start_command_after_a_save()
        self.deltas_unsaved("A" * 90_000)
        with patch.object(self.sessions, "_save_history"):
            self.sessions._event({"method": "item/updated", "params": {**self.params, "item": {
                "id": "exec-search", "type": "commandExecution", "aggregatedOutput": "B" * 90_000,
                "status": "inProgress"}}})
        self.deltas_unsaved("C" * 4096)
        expected = bounded_display("B" * 90_000 + "C" * 4096)[0]
        self.assertEqual(self.item()["aggregatedOutput"], expected)
        self.assertEqual(self.cold_item()["aggregatedOutput"], expected)

    def test_a_download_before_the_conversation_is_read_serves_the_journaled_revision(self):
        old, new = "H" * 80_000 + "A" + "T" * 80_000, "H" * 80_000 + "B" + "T" * 80_000
        self.complete(old)
        self.save_now()
        with patch.object(self.sessions, "_save_history"):
            self.complete(new)  # Only the live journal holds the correction.
        self.settled()
        self.reloaded()  # Exited: the next process has not read the conversation.
        handle = self.sessions.open_output(self.thread_id, self.turn_id, "exec-search")
        self.assertIsNotNone(handle)
        with handle:
            self.assertEqual(handle.read().decode("utf-8"), new)

    def test_failed_journals_encode_bounded_checkpoints_while_a_turn_grows(self):
        transcripts, encoded = self.store.transcripts, []
        encode = transcripts_module._encode_line

        def counted(value):
            line = encode(value)
            if isinstance(value, dict) and value.get("journalCheckpoint"):
                encoded.append(len(line))
            return line

        def no_space(journal, fd, data):
            raise OSError(errno.ENOSPC, "no room for the live journal")

        with patch.object(self.sessions, "_save_history"), \
                patch.object(transcripts_module, "_encode_line", counted), \
                patch.object(type(transcripts), "_write_live", staticmethod(no_space)), \
                patch.object(transcripts_module, "LIVE_RETRY_SECONDS", 3600):
            for index in range(400):
                self.complete("r" * 1024, f"result-{index}")
                if index == 99:
                    small = sum(encoded)
            large = sum(encoded)
        self.assertLess(large, 8 * small)  # Linear: quadratic growth would be 16 times.
        self.assertLess(large, 400 * 1100 * 4)

    def test_an_earlier_versions_journal_that_cannot_be_kept_is_never_applied_twice(self):
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": "", "status": "inProgress"}}})
        self.delta("alpha")
        self.save_now()
        self.store.transcripts.append_live(self.thread_id, {"method": "item/commandExecution/outputDelta",
                                                            "params": {**self.params, "itemId": "exec-search",
                                                                       "delta": "-old"}})
        self.reloaded()
        self.sessions._load_history_unlocked(self.thread_id)
        rename, create = os.rename, os.open

        def no_archive(source, destination, *args, **kwargs):
            if Path(source).name == "live.jsonl" and Path(destination).name.startswith("journal-"):
                raise PermissionError(errno.EACCES, "injected")
            return rename(source, destination, *args, **kwargs)

        def no_copy(path, flags, *args, **kwargs):
            if flags & os.O_CREAT and Path(path).name.startswith("journal-"):
                raise PermissionError(errno.EACCES, "injected")
            return create(path, flags, *args, **kwargs)

        with patch.object(os, "rename", no_archive), patch.object(os, "open", no_copy):
            self.save_now()
            self.settled()
        self.assertEqual(self.store.transcripts.read_turn_full(
            self.thread_id, self.turn_id)["items"][-1]["aggregatedOutput"], "alpha-old")
        self.assertEqual(self.cold_item()["aggregatedOutput"], "alpha-old")

    def test_a_journal_that_failed_repeatedly_is_retried_after_its_delay(self):
        self.start_command_after_a_save()
        faults, failed = self.fail_journal_writes(lambda data, failed: len(failed) < 2)
        with faults:
            self.deltas_unsaved("A" * 100_000, "B" * 50)  # The frame, then its first retry.
        self.assertEqual(len(failed), 2)
        self.deltas_unsaved("C")  # Healthy, but too little carried to retry yet.
        self.assertFalse(self.live_path().exists())
        later = time.monotonic() + 2 * transcripts_module.LIVE_RETRY_SECONDS  # Doubled by the second failure.
        with patch.object(transcripts_module.time, "monotonic", return_value=later):
            self.deltas_unsaved("D")
        self.assertTrue(self.live_path().exists())
        self.assertEqual(self.download_after_exit(), "A" * 100_000 + "B" * 50 + "C" + "D")

    def test_a_snapshot_without_output_and_no_later_output_serves_no_earlier_output(self):
        self.complete("A" * 90_000)
        self.save_now()
        self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
            "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None, "status": "inProgress"}}})
        self.end_turn("interrupted")
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=self.thread_id))
        self.settled()
        self.assertNotIn(RETENTION_FIELD, self.item())
        self.assertIsNone(self.sessions.open_output(self.thread_id, self.turn_id, "exec-search"))
        self.assertNotIn(RETENTION_FIELD, self.cold_item())

    def test_a_replayed_snapshot_without_output_clears_the_earlier_output_record(self):
        self.complete("A" * 90_000)
        self.save_now()
        self.assertIn("storedSha256", self.cold_item()[RETENTION_FIELD])
        with patch.object(self.sessions, "_save_history"):
            self.sessions._event({"method": "item/started", "params": {**self.params, "item": {
                "id": "exec-search", "type": "commandExecution", "aggregatedOutput": None,
                "status": "inProgress"}}})
        self.settled()
        cold = self.cold_item()  # Only the live journal holds the restart.
        self.assertIsNone(cold["aggregatedOutput"])
        self.assertNotIn(RETENTION_FIELD, cold)

    def test_a_snapshot_without_the_output_field_leaves_a_replayed_stream_as_it_is(self):
        self.start_command_after_a_save()
        self.deltas_unsaved("A" * 90_000)
        with patch.object(self.sessions, "_save_history"):
            self.sessions._event({"method": "item/updated", "params": {**self.params, "item": {
                "id": "exec-search", "type": "commandExecution", "status": "inProgress", "exitCode": None}}})
        self.deltas_unsaved("C" * 4096)
        expected = bounded_display("A" * 90_000 + "C" * 4096)[0]
        self.assertEqual(self.item()["aggregatedOutput"], expected)
        self.assertEqual(self.cold_item()["aggregatedOutput"], expected)

    def test_a_turn_snapshot_replacing_a_streamed_output_is_replayed_as_when_live(self):
        self.start_command_after_a_save()
        self.deltas_unsaved("A" * 90_000)
        with patch.object(self.sessions, "_save_history"):
            self.sessions._event({"method": "turn/started", "params": {"threadId": self.thread_id, "turn": {
                "id": self.turn_id, "status": "inProgress", "items": [{
                    "id": "exec-search", "type": "commandExecution", "aggregatedOutput": "B" * 90_000,
                    "status": "inProgress"}]}}})
        self.deltas_unsaved("C" * 4096)
        expected = bounded_display("B" * 90_000 + "C" * 4096)[0]
        self.assertEqual(self.item()["aggregatedOutput"], expected)
        self.assertEqual(self.cold_item()["aggregatedOutput"], expected)

    def test_a_download_whose_journal_cannot_be_read_fails_cleanly(self):
        self.complete("H" * 80_000 + "A" + "T" * 80_000)
        self.save_now()
        self.reloaded()
        with patch.object(self.store.transcripts, "read_turn_current", side_effect=OSError(errno.EIO, "injected")):
            self.assertIsNone(self.sessions.open_output(self.thread_id, self.turn_id, "exec-search"))
        self.assertIsNotNone(self.sessions.output_file(self.thread_id, self.turn_id, "exec-search"))

    def test_retries_of_a_failing_journal_are_spaced_by_a_doubling_delay(self):
        self.start_command_after_a_save()
        clock = [1000.0]
        faults, failed = self.fail_journal_writes(lambda data, failed: True)
        with faults, patch.object(transcripts_module.time, "monotonic", lambda: clock[0]):
            for _ in range(400):
                clock[0] += 1.01  # Each frame after the last delay, were it not doubled.
                self.deltas_unsaved("r" * 16)
        self.assertLess(len(failed), 20)

    def test_evidence_is_encoded_one_part_at_a_time(self):
        kept = "Z" * (8 << 20)
        self.sessions.journal_frame_evidence([(self.turn_id, "tool-1", kept)])
        tracemalloc.start()
        try:
            self.deltas_unsaved("after-evidence")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 4 << 20)
        self.assertEqual(len(self.evidence_texts()["tool-1"]), len(kept))


if __name__ == "__main__":
    unittest.main()
