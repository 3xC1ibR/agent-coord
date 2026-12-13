from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord import artifact_retention as retention
from agent_coord import cli
from agent_coord import desktop_runtime as runtime
from agent_coord import runtime_requests, runtime_update

NOW = 1_800_000_000.0
DAY = 86400
QUIET = ""  # A process table in which no process names a payload or a directory.


def digest(index: int) -> str:
    return f"{index:064x}"


def write_file(path: Path, content: bytes | int = b"x", *, age_days: float = 0.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * content if isinstance(content, int) else content)
    set_age(path, age_days)
    return path


def set_age(path: Path, age_days: float) -> None:
    moment = NOW - age_days * DAY
    os.utime(path, (moment, moment), follow_symlinks=False)


def age_tree(path: Path, age_days: float) -> None:
    for parent, directories, files in os.walk(path):
        for name in (*directories, *files):
            set_age(Path(parent) / name, age_days)
    set_age(path, age_days)


def snapshot(root: Path) -> dict[str, tuple]:
    """Every path beneath ``root`` with its type, size and modification time."""
    seen = {}
    for parent, directories, files in os.walk(root):
        for name in (*directories, *files):
            path = Path(parent) / name
            status = path.lstat()
            seen[str(path.relative_to(root))] = (status.st_mode, status.st_size if path.is_file() else 0,
                                                 status.st_mtime_ns)
    return seen


class StateFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name).resolve() / "agent-coord"
        self.state.mkdir()
        self.database = self.state / "state.sqlite3"
        self.runtime = runtime.runtime_directory(self.database)
        self.payloads = self.runtime / "payloads"
        self.payloads.mkdir(mode=0o700)

    def payload(self, index: int, *, age_hours: float = 24.0, size: int = 10) -> Path:
        folder = self.payloads / digest(index)
        folder.mkdir()
        (folder / "backend.json").write_bytes(b"x" * size)
        moment = NOW - age_hours * 3600
        os.utime(folder, (moment, moment))
        return folder

    def payload_series(self, count: int) -> list[Path]:
        """Payloads 1..count, each an hour newer than the one before."""
        return [self.payload(index, age_hours=24 + count - index) for index in range(1, count + 1)]

    def record(self, name: str, value) -> None:
        path = self.runtime / name
        path.parent.mkdir(parents=True, exist_ok=True)
        runtime.atomic_json(path, value)

    def serving(self, active: Path, **discovery) -> None:
        self.record("discovery.json", {"payload": str(active), "pending": None, **discovery})

    def remaining(self) -> set[str]:
        return {entry.name for entry in self.payloads.iterdir()}

    def prune(self, **options) -> dict:
        options.setdefault("process_table", QUIET)
        options.setdefault("now", NOW)
        return retention.prune_payloads(self.runtime, **options)

    def journal(self) -> list[dict]:
        return retention.read_journal(self.runtime)


class PayloadRetentionTests(StateFixture):
    def test_every_pointer_is_retained_and_the_rest_is_removed_beyond_the_margin(self):
        folders = self.payload_series(10)
        active, supervisor, pending, rollback, selected = folders[9], folders[0], folders[1], folders[2], folders[3]
        self.serving(active, pending=str(pending))
        self.record("supervisor.json", {"pid": 4242, "coordinator_pid": 4243, "payload": str(active),
                                        "supervisor_payload": str(supervisor)})
        self.record("selected.json", {"payload": str(selected)})
        self.record("update.json", {"id": "u1", "phase": "committed", "previous": str(rollback),
                                    "target": str(active)})

        plan = retention.plan_payload_retention(self.runtime, process_table=QUIET, now=NOW)
        reasons = {item["digest"]: item["retained_for"] for item in plan["payloads"]}
        self.assertIn("active coordinator", reasons[active.name])
        self.assertIn("update target", reasons[active.name])
        self.assertEqual(reasons[supervisor.name], ["active supervisor"])
        self.assertEqual(reasons[pending.name], ["pending activation"])
        self.assertEqual(reasons[rollback.name], ["rollback pointer"])
        self.assertEqual(reasons[selected.name], ["selected interface payload"])
        # The two most recent superseded payloads are the margin; the active one does not use a place.
        self.assertEqual(reasons[digest(9)], ["rollback margin"])
        self.assertEqual(reasons[digest(8)], ["rollback margin"])
        self.assertEqual(plan["removable"], [digest(7), digest(6), digest(5)])
        self.assertEqual(plan["reclaimable_bytes"], 30)
        self.assertEqual(self.remaining(), {digest(index) for index in range(1, 11)}, "planning removes nothing")

        outcome = self.prune()
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(set(outcome["removed"]), {digest(5), digest(6), digest(7)})
        self.assertEqual(outcome["reclaimed_bytes"], 30)
        self.assertEqual(self.remaining(), {digest(index) for index in (1, 2, 3, 4, 8, 9, 10)})
        self.assertEqual(self.journal()[-1]["outcome"], "completed")
        self.assertEqual(set(self.journal()[-1]["removed"]), {digest(5), digest(6), digest(7)})

        again = self.prune()
        self.assertEqual((again["status"], again["removed"]), ("completed", []))
        self.assertEqual(self.remaining(), {digest(index) for index in (1, 2, 3, 4, 8, 9, 10)})

    def test_an_update_in_progress_defers_all_removal(self):
        folders = self.payload_series(6)
        self.serving(folders[5])
        for phase in ("accepted", "draining", "prepared", "trial"):
            with self.subTest(phase=phase):
                self.record("update.json", {"id": "u1", "phase": phase, "previous": str(folders[5]),
                                            "target": str(folders[0])})
                outcome = self.prune()
                self.assertEqual((outcome["status"], outcome["removed"]), ("skipped", []))
                self.assertEqual(outcome["reason"], "A backend update is in progress.")
                self.assertEqual(len(self.remaining()), 6)

    def test_terminal_update_phases_keep_both_ends_of_the_update(self):
        for phase in ("committed", "rolled-back", "failed"):
            with self.subTest(phase=phase):
                for entry in self.payloads.iterdir():
                    shutil.rmtree(entry)
                folders = self.payload_series(6)
                self.serving(folders[5])
                self.record("update.json", {"id": "u1", "phase": phase, "previous": str(folders[0]),
                                            "target": str(folders[1])})
                self.prune()
                self.assertEqual(self.remaining(), {digest(index) for index in (1, 2, 4, 5, 6)})

    def test_a_payload_named_by_any_live_process_is_retained(self):
        folders = self.payload_series(7)
        self.serving(folders[6])
        table = "\n".join([
            f"  811 {folders[0]}/runtime/bin/python3 -m agent_coord.jobs supervise --job-id nightly",
            f"  812 /usr/bin/python3 -m agent_coord.provider_transport PYTHONPATH={folders[1]}/backend HOME=/Users/x",
            f"  813 /bin/zsh -l PATH=/usr/bin:{folders[2]}/bin:/bin",
        ]) + "\n"
        outcome = self.prune(process_table=table)
        self.assertEqual(outcome["removed"], [digest(4)])
        reasons = {item["digest"]: item["retained_for"] for item in outcome["plan"]["payloads"]}
        for index in (1, 2, 3):
            self.assertEqual(reasons[digest(index)], ["live process"])

    def test_the_live_process_table_protects_a_running_child(self):
        folders = self.payload_series(5)
        self.serving(folders[4])
        environment = {**os.environ, "RETENTION_FIXTURE_PATH": str(folders[0] / "backend")}
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], env=environment)
        try:
            outcome = retention.prune_payloads(self.runtime, now=NOW)
        finally:
            child.kill()
            child.wait()
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(outcome["removed"], [digest(2)])
        self.assertIn(digest(1), self.remaining())

    def test_recorded_process_identifiers_cannot_disable_retention(self):
        # A stale identifier reused by another user's process (identifier 1
        # always is one) once made the pruner return without removing anything.
        folders = self.payload_series(6)
        self.serving(folders[5], pid=1, edge_pid=1,
                     transport={"pid": 1, "providers": [{"pid": 1, "pgid": 1, "thread_id": "t", "channel": "c"}]})
        self.record("provider-transport/owner.json", {"pid": 1})
        self.record("runtime-edge/owner.json", {"pid": 1})
        outcome = self.prune()
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(set(outcome["removed"]), {digest(1), digest(2), digest(3)})

    def test_an_unreadable_record_fails_closed_and_is_journaled(self):
        folders = self.payload_series(6)
        self.serving(folders[5])
        (self.runtime / "supervisor.json").write_text("{not json")
        outcome = self.prune()
        self.assertEqual((outcome["status"], outcome["removed"]), ("failed", []))
        self.assertIn("supervisor.json", outcome["reason"])
        self.assertEqual(len(self.remaining()), 6)
        entry = self.journal()[-1]
        self.assertEqual((entry["outcome"], entry["operation"], entry["surface"]), ("failed", "payloads", "runtime"))
        self.assertIn("supervisor.json", entry["reason"])

    def test_an_unavailable_process_table_fails_closed_and_is_journaled(self):
        folders = self.payload_series(6)
        self.serving(folders[5])
        with patch.object(retention, "read_process_table",
                          side_effect=retention.RetentionUnavailable("The process table could not be read: denied")):
            outcome = retention.prune_payloads(self.runtime, now=NOW)
        self.assertEqual((outcome["status"], outcome["removed"]), ("failed", []))
        self.assertEqual(len(self.remaining()), 6)
        self.assertEqual(self.journal()[-1]["reason"], "The process table could not be read: denied")

    def test_process_table_reader_reports_failure_instead_of_an_empty_table(self):
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="ps: denied")
        empty = subprocess.CompletedProcess([], 0, stdout="\n", stderr="")
        for effect in ({"return_value": failed}, {"return_value": empty}, {"side_effect": OSError("no ps")},
                       {"side_effect": subprocess.TimeoutExpired("ps", 20)}):
            with self.subTest(effect=effect), patch.object(retention.sys, "platform", "darwin"), \
                    patch.object(retention.subprocess, "run", **effect):
                with self.assertRaises(retention.RetentionUnavailable):
                    retention.read_process_table()

    def test_linux_process_table_is_read_from_the_process_filesystem(self):
        proc = self.state / "proc"
        for identifier, command, environment in (
                ("41", b"/payloads/x/python3\0-m\0agent_coord.jobs\0", b"HOME=/home/u\0PYTHONPATH=/p/payloads/" + digest(7).encode() + b"/backend\0"),
                ("42", b"/usr/bin/sleep\x0060\x00", None)):
            (proc / identifier).mkdir(parents=True)
            (proc / identifier / "cmdline").write_bytes(command)
            if environment is not None:
                (proc / identifier / "environ").write_bytes(environment)
        (proc / "43").mkdir()  # Exited between the listing and the read.
        (proc / "meminfo").write_text("MemTotal: 1 kB")
        table = retention._read_proc_table(str(proc))
        self.assertEqual(sorted(table.splitlines()), [
            "41 /payloads/x/python3 -m agent_coord.jobs  HOME=/home/u PYTHONPATH=/p/payloads/" + digest(7) + "/backend ",
            "42 /usr/bin/sleep 60 ",
            "43 ",
        ])
        with patch.object(retention.sys, "platform", "linux"), \
                patch.object(retention, "_read_proc_table", return_value=table) as reader:
            self.assertEqual(retention.read_process_table(), table)
            reader.assert_called_once_with()
        (self.state / "empty").mkdir()
        for unusable in ("absent", "empty"):
            with self.subTest(root=unusable), self.assertRaises(retention.RetentionUnavailable):
                retention._read_proc_table(str(self.state / unusable))

    def test_without_an_active_pointer_nothing_is_superseded(self):
        self.payload_series(6)
        outcome = self.prune()
        self.assertEqual((outcome["status"], outcome["removed"]), ("skipped", []))
        self.assertEqual(outcome["reason"], "No runtime record identifies a retained payload as active.")
        # A pointer to a payload that is no longer on disk identifies nothing either.
        self.serving(self.payloads / digest(99))
        self.assertEqual(self.prune()["status"], "skipped")
        self.assertEqual(len(self.remaining()), 6)

    def test_the_running_runtime_can_supply_the_pointers_it_holds_in_memory(self):
        folders = self.payload_series(6)
        outcome = self.prune(active_payload=folders[5], extra_protected=(folders[0], None))
        self.assertEqual(set(outcome["removed"]), {digest(2), digest(3)})
        reasons = {item["digest"]: item["retained_for"] for item in outcome["plan"]["payloads"]}
        self.assertEqual(reasons[digest(6)], ["active coordinator"])
        self.assertEqual(reasons[digest(1)], ["held by the running runtime"])

    def test_a_launch_in_progress_defers_removal(self):
        folders = self.payload_series(6)
        self.serving(folders[5])
        launcher = runtime.lock_file(self.runtime / "launch.lock")
        try:
            outcome = self.prune()
        finally:
            os.close(launcher)
        self.assertEqual((outcome["status"], outcome["removed"]), ("skipped", []))
        self.assertEqual(outcome["reason"], "A runtime launch holds the launch lock.")
        self.assertEqual(len(self.remaining()), 6)
        self.assertEqual(len(self.prune()["removed"]), 3, "the lock is released after each run")

    def test_a_recently_staged_payload_is_retained_whatever_its_rank(self):
        folders = self.payload_series(4)
        self.serving(folders[3])
        fresh = [self.payload(index, age_hours=0.5 - index / 1000) for index in (20, 21, 22)]
        outcome = self.prune()
        self.assertEqual(outcome["removed"], [digest(3), digest(2), digest(1)])
        for folder in fresh:
            self.assertIn(folder.name, self.remaining())

    def test_the_margin_cannot_be_configured_below_two(self):
        folders = self.payload_series(6)
        self.serving(folders[5])
        outcome = self.prune(keep_recent=0)
        self.assertEqual(self.remaining(), {digest(4), digest(5), digest(6)})
        self.assertEqual(outcome["plan"]["keep_recent"], 2)
        wider = retention.plan_payload_retention(self.runtime, keep_recent=5, process_table=QUIET, now=NOW)
        self.assertEqual(wider["removable"], [])

    def test_only_payload_directories_are_ever_candidates(self):
        folders = self.payload_series(6)
        self.serving(folders[5])
        staging = self.payloads / "stage-inflight"
        staging.mkdir()
        os.utime(staging, (NOW - 90 * DAY, NOW - 90 * DAY))
        (self.payloads / "notes.txt").write_text("kept")
        (self.payloads / ("a" * 63)).mkdir()
        outside = self.state / "outside"
        outside.mkdir()
        (outside / "kept.txt").write_text("kept")
        os.symlink(outside, self.payloads / digest(77))
        self.prune()
        self.assertEqual(self.remaining(), {digest(4), digest(5), digest(6), "stage-inflight", "notes.txt",
                                            "a" * 63, digest(77)})
        self.assertEqual((outside / "kept.txt").read_text(), "kept")

    def test_an_interrupted_removal_is_finished_by_the_next_run(self):
        folders = self.payload_series(4)
        self.serving(folders[3])
        leftover = self.payloads / ".prune-0123456789abcdef"
        (leftover / "backend").mkdir(parents=True)
        (leftover / "backend" / "module.py").write_text("x")
        self.prune()
        self.assertFalse(leftover.exists())
        self.assertEqual(self.remaining(), {digest(2), digest(3), digest(4)})

    def test_a_removal_error_is_journaled_and_does_not_stop_the_run(self):
        folders = self.payload_series(6)
        self.serving(folders[5])
        rename = os.rename

        def failing(source, target):
            if Path(source).name == digest(2):
                raise PermissionError(13, "Permission denied")
            return rename(source, target)

        with patch.object(retention.os, "rename", side_effect=failing):
            outcome = self.prune()
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(set(outcome["removed"]), {digest(1), digest(3)})
        self.assertEqual(outcome["failures"][0]["digest"], digest(2))
        self.assertIn(digest(2), self.remaining())
        entry = self.journal()[-1]
        self.assertEqual(entry["outcome"], "failed")
        self.assertEqual(entry["context"]["failures"][0]["digest"], digest(2))

    def test_an_unexpected_error_is_contained_and_journaled(self):
        folders = self.payload_series(6)
        self.serving(folders[5])
        with patch.object(retention, "plan_payload_retention", side_effect=RuntimeError("unexpected")):
            outcome = self.prune()
        self.assertEqual((outcome["status"], outcome["reason"]), ("failed", "RuntimeError: unexpected"))
        self.assertEqual(len(self.remaining()), 6)
        self.assertEqual(self.journal()[-1]["reason"], "RuntimeError: unexpected")

    def test_a_pointer_written_after_planning_is_honored(self):
        folders = self.payload_series(6)
        self.serving(folders[5])
        references = retention._record_references
        calls = []

        def attach_between_plan_and_removal(directory, payloads_directory):
            calls.append(1)
            if len(calls) == 2:  # The first re-read, immediately before the first removal.
                self.record("selected.json", {"payload": str(folders[2])})
            return references(directory, payloads_directory)

        with patch.object(retention, "_record_references", side_effect=attach_between_plan_and_removal):
            outcome = self.prune()
        self.assertEqual(set(outcome["removed"]), {digest(1), digest(2)})
        self.assertIn(digest(3), self.remaining())

    def test_an_update_that_begins_after_planning_stops_removal(self):
        folders = self.payload_series(6)
        self.serving(folders[5])
        in_progress = iter([False, False, True])
        with patch.object(retention, "_update_in_progress", side_effect=lambda directory: next(in_progress)):
            outcome = self.prune()
        self.assertEqual(outcome["status"], "failed")
        self.assertEqual(len(outcome["removed"]), 1)
        self.assertEqual(len(self.remaining()), 5)

    def test_an_absent_payload_directory_is_not_created_or_journaled(self):
        empty = runtime.runtime_directory(self.state / "other.sqlite3")
        outcome = retention.prune_payloads(empty, process_table=QUIET, now=NOW)
        self.assertEqual(outcome["status"], "absent")
        self.assertEqual(list(empty.iterdir()), [])

    def test_the_runtime_entry_point_keeps_its_contract(self):
        folders = self.payload_series(6)
        self.serving(folders[5])
        runtime_update.write(self.runtime, {"id": "u", "phase": "committed", "previous": str(folders[0]),
                                            "target": str(folders[5])})
        with patch.object(retention.time, "time", return_value=NOW):
            removed = runtime.prune_obsolete_payloads(self.runtime, inspect_live_processes=False)
        self.assertEqual(set(removed), {digest(2), digest(3)})


class RuntimeScheduleTests(StateFixture):
    def test_the_serving_runtime_applies_retention_once_and_protects_what_it_holds(self):
        active, pending = self.payload(1), self.payload(2)
        instance = runtime.Runtime(self.database, active, owner_fd=None)
        instance.pending = pending
        ran = threading.Event()
        calls = []

        def automatic(database, *, active_payload=None, extra_protected=()):
            calls.append((database, active_payload, extra_protected))
            ran.set()

        with patch.object(retention, "run_automatic", side_effect=automatic), \
                patch.object(runtime, "ARTIFACT_RETENTION_INTERVAL_SECONDS", 3600):
            instance._start_artifact_retention()
            instance._start_artifact_retention()
            self.assertTrue(ran.wait(10))
            instance.stopping.set()
        self.assertEqual(calls, [(str(self.database), active, (active, pending))])

    def test_a_deferred_run_is_retried_soon_and_a_finished_run_waits_a_day(self):
        instance = runtime.Runtime(self.database, self.payload(1), owner_fd=None)
        reports = iter([{"payloads": {"status": "skipped"}}, {"payloads": {"status": "completed"}}, None])
        waits = []

        def wait(seconds):
            waits.append(seconds)
            return len(waits) == 3

        with patch.object(retention, "run_automatic", side_effect=lambda *_, **__: next(reports)), \
                patch.object(instance.stopping, "wait", side_effect=wait):
            instance._retain_artifacts()
        self.assertEqual(waits, [runtime.ARTIFACT_RETENTION_RETRY_SECONDS,
                                 runtime.ARTIFACT_RETENTION_INTERVAL_SECONDS,
                                 runtime.ARTIFACT_RETENTION_INTERVAL_SECONDS])
        self.assertEqual((runtime.ARTIFACT_RETENTION_RETRY_SECONDS, runtime.ARTIFACT_RETENTION_INTERVAL_SECONDS),
                         (600, 86400))

    def test_the_automatic_run_never_raises_and_journals_its_failure(self):
        self.serving(self.payload(1))
        with patch.object(retention, "enforce", side_effect=RuntimeError("unexpected")):
            self.assertIsNone(retention.run_automatic(self.database))
        entry = self.journal()[-1]
        self.assertEqual((entry["outcome"], entry["operation"], entry["reason"]),
                         ("failed", "retention", "RuntimeError: unexpected"))


class DirectoryFixture(StateFixture):
    LIMITS = {"maximum_age_days": 30, "maximum_total_bytes": None}

    def setUp(self):
        super().setUp()
        self.reports = self.state / "reports"
        self.reports.mkdir()

    def run_directory(self, name="old", *, age_days: float, size: int = 100, files: int = 1) -> Path:
        folder = self.reports / name
        for index in range(files):
            write_file(folder / f"evidence-{index}.log", size)
        age_tree(folder, age_days)
        return folder

    def plan(self, limits=None, **options) -> dict:
        options.setdefault("process_table", QUIET)
        options.setdefault("open_paths", [])
        return retention.plan_directory_retention(self.reports, limits=limits or self.LIMITS, now=NOW, **options)

    def apply(self, limits=None, **options) -> dict:
        options.setdefault("process_table", QUIET)
        options.setdefault("open_paths", [])
        return retention.enforce_directory_retention(self.reports, self.runtime, limits=limits or self.LIMITS,
                                                     now=NOW, **options)

    def names(self) -> set[str]:
        return {entry.name for entry in self.reports.iterdir()}


class DirectoryRetentionTests(DirectoryFixture):
    def test_entries_beyond_the_age_limit_are_removed_whole(self):
        self.run_directory("run-october", age_days=45, files=3)
        self.run_directory("run-november", age_days=20)
        write_file(self.reports / "summary-old.json", 40, age_days=31)
        write_file(self.reports / "summary-new.json", 40, age_days=29)

        plan = self.plan()
        self.assertEqual(plan["removable"], ["run-october", "summary-old.json"])
        self.assertEqual((plan["total_bytes"], plan["reclaimable_bytes"], plan["retained_bytes"]), (480, 340, 140))
        decisions = {item["name"]: item for item in plan["entries"]}
        self.assertEqual(decisions["run-october"]["removed_for"], "older than the age limit")
        self.assertEqual(decisions["run-november"]["retained_for"], ["within the limits"])
        self.assertEqual(self.names(), {"run-october", "run-november", "summary-old.json", "summary-new.json"})

        outcome = self.apply()
        self.assertEqual((outcome["status"], outcome["reclaimed_bytes"]), ("completed", 340))
        self.assertEqual(self.names(), {"run-november", "summary-new.json"})
        entry = self.journal()[-1]
        self.assertEqual((entry["operation"], entry["outcome"], entry["reclaimed_bytes"]),
                         ("reports", "completed", 340))
        self.assertEqual(self.apply()["removed"], [])

    def test_the_size_limit_removes_the_oldest_entries_and_keeps_the_newest(self):
        for name, age in (("a", 28), ("b", 21), ("c", 14), ("d", 9)):
            self.run_directory(name, age_days=age, size=100)
        limits = {"maximum_age_days": None, "maximum_total_bytes": 250}
        plan = self.plan(limits)
        self.assertEqual(plan["removable"], ["a", "b"])
        self.assertEqual(plan["retained_bytes"], 200)
        self.assertEqual({item["name"]: item.get("removed_for") for item in plan["entries"]}["a"],
                         "total size exceeds the limit")
        self.apply(limits)
        self.assertEqual(self.names(), {"c", "d"})

    def test_no_limits_remove_nothing(self):
        self.run_directory("ancient", age_days=900, size=10_000)
        plan = self.plan({"maximum_age_days": None, "maximum_total_bytes": None})
        self.assertEqual(plan["removable"], [])

    def test_anything_modified_within_seven_days_is_retained_under_every_limit(self):
        recent = self.run_directory("recent", age_days=6.9, size=10_000)
        nested = self.run_directory("old-with-one-new-file", age_days=200, size=10_000, files=4)
        set_age(write_file(nested / "deep" / "inner" / "fresh.log", 10_000), 3)
        set_age(nested / "deep" / "inner", 200)
        set_age(nested / "deep", 200)
        set_age(nested, 200)
        self.run_directory("old", age_days=7.1, size=10_000)
        limits = {"maximum_age_days": 0, "maximum_total_bytes": 0}
        for minimum in (7, 0, -5):
            with self.subTest(minimum=minimum):
                plan = self.plan(limits, minimum_age_days=minimum)
                self.assertEqual(plan["removable"], ["old"])
                self.assertEqual(plan["limits"]["minimum_age_days"], 7)
        decisions = {item["name"]: item["retained_for"] for item in self.plan(limits)["entries"]}
        self.assertEqual(decisions["recent"], ["modified within 7 days"])
        self.assertEqual(decisions["old-with-one-new-file"], ["modified within 7 days"])
        self.apply(limits)
        self.assertEqual(self.names(), {"recent", "old-with-one-new-file"})
        self.assertTrue((recent / "evidence-0.log").exists())

    def test_a_longer_minimum_age_is_honored(self):
        self.run_directory("ten-days", age_days=10)
        limits = {"maximum_age_days": 0, "maximum_total_bytes": 0}
        self.assertEqual(self.plan(limits, minimum_age_days=14)["removable"], [])
        self.assertEqual(self.plan(limits, minimum_age_days=7)["removable"], ["ten-days"])

    def test_an_entry_in_use_by_a_live_process_is_retained(self):
        named = self.run_directory("named", age_days=90)
        opened = self.run_directory("opened", age_days=90)
        working = self.run_directory("working", age_days=90)
        self.run_directory("idle", age_days=90)
        self.run_directory("opened-suffix", age_days=90)
        table = f" 700 /usr/bin/python3 replay.py --snapshot {named}/evidence-0.log\n"
        plan = self.plan(process_table=table, open_paths=[str(opened / "evidence-0.log"), str(working)])
        self.assertEqual(plan["removable"], ["idle", "opened-suffix"])
        decisions = {item["name"]: item["retained_for"] for item in plan["entries"]}
        self.assertEqual(decisions["named"], ["named by a live process"])
        self.assertEqual(decisions["opened"], ["open in a live process"])
        self.assertEqual(decisions["working"], ["open in a live process"])

    @unittest.skipUnless(sys.platform == "darwin", "lsof ships with macOS, the application's platform")
    def test_the_live_open_file_table_protects_an_open_file_and_a_working_directory(self):
        opened = self.run_directory("opened", age_days=90)
        working = self.run_directory("working", age_days=90)
        self.run_directory("idle", age_days=90)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=working)
        try:
            with (opened / "evidence-0.log").open("rb"):
                outcome = retention.enforce_directory_retention(self.reports, self.runtime, limits=self.LIMITS, now=NOW)
        finally:
            child.kill()
            child.wait()
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(outcome["removed"], ["idle"])
        self.assertEqual(self.names(), {"opened", "working"})

    def test_unavailable_safety_inputs_fail_closed_and_are_journaled(self):
        self.run_directory("old", age_days=90)
        unavailable = retention.RetentionUnavailable("unavailable for the test")
        for reader in ("read_process_table", "read_open_paths"):
            with self.subTest(reader=reader), patch.object(retention, reader, side_effect=unavailable):
                options = {"process_table": None} if reader == "read_process_table" else {"open_paths": None}
                outcome = self.apply(**options)
                self.assertEqual((outcome["status"], outcome["removed"]), ("failed", []))
                self.assertEqual(self.names(), {"old"})
                self.assertEqual(self.journal()[-1]["outcome"], "failed")
                self.assertEqual(self.journal()[-1]["reason"], "unavailable for the test")

    def test_open_file_reader_distinguishes_an_error_from_nothing_open(self):
        def completed(code, stdout="", stderr=""):
            return subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)

        with patch.object(retention.subprocess, "run", return_value=completed(1)):
            self.assertEqual(retention.read_open_paths(self.reports), [])
        with patch.object(retention.subprocess, "run", return_value=completed(0, "p12\nn/a/b\nn/a/c d\n")):
            self.assertEqual(retention.read_open_paths(self.reports), ["/a/b", "/a/c d"])
        for effect in ({"return_value": completed(1, stderr="lsof: status error")}, {"return_value": completed(2)},
                       {"side_effect": FileNotFoundError("lsof")}, {"side_effect": subprocess.TimeoutExpired("lsof", 1)}):
            with self.subTest(effect=effect), patch.object(retention.subprocess, "run", **effect):
                with self.assertRaises(retention.RetentionUnavailable):
                    retention.read_open_paths(self.reports)

    def test_an_entry_that_cannot_be_measured_is_retained(self):
        self.run_directory("readable", age_days=90)
        self.run_directory("unreadable", age_days=90)
        measure = retention.measure_tree

        def failing(path):
            if Path(path).name == "unreadable":
                raise PermissionError(13, "Permission denied")
            return measure(path)

        with patch.object(retention, "measure_tree", side_effect=failing):
            outcome = self.apply()
        self.assertEqual(outcome["removed"], ["readable"])
        self.assertEqual(self.names(), {"unreadable"})

    def test_symbolic_links_are_never_followed_or_removed(self):
        outside = self.state / "transcripts"
        kept = write_file(outside / "conversation.jsonl", 500, age_days=400)
        age_tree(outside, 400)
        os.symlink(outside, self.reports / "linked-run")
        set_age(self.reports / "linked-run", 400)
        run = self.run_directory("run-with-link", age_days=90)
        os.symlink(kept, run / "pointer.jsonl")
        os.symlink(outside, run / "pointer-directory")
        age_tree(run, 90)

        plan = self.plan()
        decisions = {item["name"]: item for item in plan["entries"]}
        self.assertEqual(decisions["linked-run"]["retained_for"], ["symbolic link"])
        self.assertEqual(plan["removable"], ["run-with-link"])
        self.assertLess(decisions["run-with-link"]["bytes"], 500, "a link is measured as a link")
        self.apply()
        self.assertEqual(self.names(), {"linked-run"})
        self.assertEqual(kept.stat().st_size, 500)

    def test_a_directory_that_is_a_symbolic_link_is_not_enumerated(self):
        elsewhere = self.state / "providers"
        write_file(elsewhere / "old" / "auth.json", 10, age_days=400)
        age_tree(elsewhere, 400)
        self.reports.rmdir()
        os.symlink(elsewhere, self.reports)
        outcome = self.apply()
        self.assertEqual((outcome["status"], outcome["removed"]), ("skipped", []))
        self.assertTrue((elsewhere / "old" / "auth.json").exists())

    def test_hidden_entries_are_left_alone(self):
        write_file(self.reports / ".DS_Store", 10, age_days=400)
        write_file(self.reports / ".keep" / "note", 10, age_days=400)
        age_tree(self.reports / ".keep", 400)
        self.assertEqual(self.plan()["entries"], [])
        self.apply()
        self.assertEqual(self.names(), {".DS_Store", ".keep"})

    def test_an_interrupted_removal_is_finished_by_the_next_run(self):
        leftover = self.reports / (retention.DISCARD_PREFIX + "0123")
        write_file(leftover / "partial.log", 10, age_days=1)
        write_file(self.reports / (retention.DISCARD_PREFIX + "file"), 10, age_days=1)
        self.apply()
        self.assertEqual(self.names(), set())

    def test_a_removal_error_is_journaled_and_does_not_stop_the_run(self):
        self.run_directory("a", age_days=90)
        self.run_directory("b", age_days=80)
        rename = os.rename

        def failing(source, target):
            if Path(source).name == "a":
                raise PermissionError(13, "Permission denied")
            return rename(source, target)

        with patch.object(retention.os, "rename", side_effect=failing):
            outcome = self.apply()
        self.assertEqual((outcome["status"], outcome["removed"]), ("failed", ["b"]))
        self.assertEqual(self.names(), {"a"})
        self.assertEqual(self.journal()[-1]["context"]["failures"][0]["name"], "a")

    def test_concurrent_runs_exclude_each_other(self):
        self.run_directory("old", age_days=90)
        guard = runtime.lock_file(self.runtime / "retention.lock")
        try:
            outcome = self.apply()
        finally:
            os.close(guard)
        self.assertEqual((outcome["status"], outcome["reason"]), ("skipped", "Another retention run is in progress."))
        self.assertEqual(self.names(), {"old"})

    def test_an_unexpected_error_is_contained_and_journaled(self):
        self.run_directory("old", age_days=90)
        with patch.object(retention, "plan_directory_retention", side_effect=RuntimeError("unexpected")):
            outcome = self.apply()
        self.assertEqual((outcome["status"], outcome["reason"]), ("failed", "RuntimeError: unexpected"))
        self.assertEqual(self.names(), {"old"})

    def test_an_absent_directory_is_reported_without_a_journal_entry(self):
        self.reports.rmdir()
        self.assertEqual(self.plan()["status"], "absent")
        self.assertEqual(self.apply()["status"], "absent")
        self.assertEqual(self.journal(), [])


class PolicyTests(StateFixture):
    def test_the_default_policy_inspects_and_never_enforces_by_itself(self):
        policy = retention.load_policy(self.database)
        self.assertFalse(policy["automatic"])
        self.assertEqual(policy["minimum_age_days"], 7)
        self.assertEqual(set(policy["directories"]), {"reports", "analysis"})
        self.assertFalse(retention.policy_path(self.database).exists())

    def test_a_saved_policy_is_merged_with_the_defaults(self):
        retention.save_policy(self.database, {"automatic": True, "minimum_age_days": 10,
                                              "directories": {"reports": {"maximum_age_days": 60}}})
        policy = retention.load_policy(self.database)
        self.assertTrue(policy["automatic"])
        self.assertEqual(policy["minimum_age_days"], 10)
        self.assertEqual(policy["directories"]["reports"],
                         {"maximum_age_days": 60, "maximum_total_bytes": 512 * 1024 * 1024})
        self.assertEqual(policy["directories"]["analysis"], retention.DIRECTORY_DEFAULTS["analysis"])
        self.assertEqual(retention.policy_path(self.database).name, "state.sqlite3.retention.json")

    def test_a_policy_cannot_weaken_the_boundary(self):
        invalid = [
            [],
            {"minimum_age_days": 6.9},
            {"minimum_age_days": True},
            {"minimum_age_days": "7"},
            {"automatic": "yes"},
            {"directories": {"transcripts": {"maximum_age_days": 30}}},
            {"directories": {"providers": {}}},
            {"directories": {"../state.sqlite3": {}}},
            {"directories": {"reports": {"maximum_total_bytes": -1}}},
            {"directories": {"reports": {"maximum_total_bytes": 1.5}}},
            {"directories": {"reports": {"maximum_age_days": "30"}}},
            {"directories": {"reports": {"path": "/"}}},
            {"directories": ["reports"]},
            {"roots": ["/"]},
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(retention.RetentionPolicyError):
                retention.validate_policy(value)
        for text in ("{not json", json.dumps({"directories": {"jobs": {}}})):
            retention.policy_path(self.database).write_text(text)
            with self.subTest(text=text), self.assertRaises(retention.RetentionPolicyError):
                retention.load_policy(self.database)


class WholeStateTests(StateFixture):
    """The complete entry points against a state directory shaped like a live one."""

    PROTECTED = (
        "state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm", "search.sqlite3", "search.sqlite3-wal",
        "search.sqlite3-shm", "state.sqlite3.push.sqlite3", "state.sqlite3.external-work-token", "jev.json",
        "transcripts/thread-1/turn.jsonl", "providers/codex/auth.json", "providers/claude/conversations.sqlite3",
        "prompts/prompt.txt", "jobs/job-1/output.log", "diagnostics/build-1/trace.json",
        ".state.sqlite3.runtime/update-backup.sqlite3", ".state.sqlite3.runtime/update-backup.sqlite3-wal",
        ".state.sqlite3.runtime/update-backup.sqlite3-shm", ".state.sqlite3.runtime/update-backup.json",
        ".state.sqlite3.runtime/runtime.log", ".state.sqlite3.runtime/provider-transport/generations/1/journal",
    )

    def setUp(self):
        super().setUp()
        for name in self.PROTECTED:
            write_file(self.state / name, 64, age_days=400)
        for name in ("transcripts", "providers", "prompts", "jobs", "diagnostics"):
            age_tree(self.state / name, 400)
        folders = self.payload_series(6)
        self.serving(folders[5])
        self.record("update.json", {"id": "u", "phase": "committed", "previous": str(folders[4]),
                                    "target": str(folders[5])})
        for name in ("reports", "analysis"):
            write_file(self.state / name / "run-old" / "snapshot.sqlite3", 1000, age_days=90)
            write_file(self.state / name / "run-old" / "snapshot.sqlite3-wal", 1000, age_days=90)
            age_tree(self.state / name / "run-old", 90)
            write_file(self.state / name / "run-new" / "evidence.log", 1000, age_days=1)
        self.expected_removed = {".state.sqlite3.runtime/payloads/" + digest(index) for index in (1, 2, 3)} | {
            name + "/run-old" for name in ("reports", "analysis")}

    def quiet(self):
        return (patch.object(retention, "read_process_table", return_value=QUIET),
                patch.object(retention, "read_open_paths", return_value=[]))

    def removed_since(self, before: dict) -> set[str]:
        after = snapshot(self.state)
        removed_roots = {path for path in before if path not in after
                         and not any(parent in before and parent not in after
                                     for parent in map(str, Path(path).parents) if parent != ".")}
        for path, attributes in after.items():
            if path in before and not path.endswith(("retention-journal.jsonl", "/payloads", "reports", "analysis",
                                                     ".state.sqlite3.runtime")):
                self.assertEqual(before[path], attributes, path + " was modified")
        return removed_roots

    def test_inspection_reports_the_plan_and_writes_nothing(self):
        before = snapshot(self.state)
        first, second = self.quiet()
        with first, second:
            report = retention.inspect(self.database, now=NOW)
        self.assertEqual(snapshot(self.state), before)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["payloads"]["removable"], [digest(3), digest(2), digest(1)])
        self.assertEqual(report["directories"]["reports"]["removable"], ["run-old"])
        self.assertEqual(report["directories"]["analysis"]["removable"], ["run-old"])
        self.assertEqual(report["reclaimable_bytes"], 30 + 2000 + 2000)
        self.assertEqual(report["recent_failures"], [])

    def test_enforcement_removes_only_superseded_payloads_and_expired_runs(self):
        before = snapshot(self.state)
        first, second = self.quiet()
        with first, second:
            report = retention.enforce(self.database, now=NOW)
        self.assertEqual(report["reclaimed_bytes"], 30 + 2000 + 2000)
        self.assertEqual(self.removed_since(before), self.expected_removed)
        for name in self.PROTECTED:
            self.assertEqual((self.state / name).stat().st_size, 64, name)
        added = set(snapshot(self.state)) - set(before)
        self.assertEqual(added, {".state.sqlite3.runtime/retention-journal.jsonl",
                                 ".state.sqlite3.runtime/retention.lock", ".state.sqlite3.runtime/launch.lock"})

    def test_the_most_aggressive_policy_still_cannot_reach_beyond_its_directories(self):
        retention.save_policy(self.database, {"automatic": True, "directories": {
            name: {"maximum_age_days": 0, "maximum_total_bytes": 0} for name in ("reports", "analysis")}})
        before = snapshot(self.state)
        first, second = self.quiet()
        with first, second:
            retention.enforce(self.database, now=NOW)
        self.assertEqual(self.removed_since(before), self.expected_removed)
        self.assertTrue((self.state / "reports/run-new/evidence.log").exists())

    def test_the_automatic_run_leaves_directories_alone_until_the_policy_enables_it(self):
        first, second = self.quiet()
        with first, second, patch.object(retention.time, "time", return_value=NOW):
            report = retention.run_automatic(self.database)
            self.assertEqual(report["directories"], {})
            self.assertEqual(len(report["payloads"]["removed"]), 3)
            self.assertTrue((self.state / "reports/run-old").exists())
            self.assertTrue((self.state / "analysis/run-old").exists())

            retention.save_policy(self.database, {"automatic": True})
            report = retention.run_automatic(self.database)
            self.assertEqual(report["directories"]["reports"]["removed"], ["run-old"])
            self.assertEqual(report["directories"]["analysis"]["removed"], ["run-old"])
            self.assertFalse((self.state / "reports/run-old").exists())
            self.assertTrue((self.state / "reports/run-new").exists())

    def test_an_invalid_policy_stops_directory_enforcement_and_is_journaled(self):
        retention.policy_path(self.database).write_text(json.dumps({"directories": {"transcripts": {}}}))
        first, second = self.quiet()
        with first, second:
            report = retention.enforce(self.database, now=NOW)
            inspection = retention.inspect(self.database, now=NOW)
        self.assertIn("transcripts", report["policy_error"])
        self.assertEqual(report["directories"], {})
        self.assertEqual(len(report["payloads"]["removed"]), 3, "payload retention does not depend on the policy")
        self.assertTrue((self.state / "reports/run-old").exists())
        self.assertTrue((self.state / "transcripts/thread-1/turn.jsonl").exists())
        failure = [entry for entry in self.journal() if entry["operation"] == "policy"][-1]
        self.assertEqual(failure["outcome"], "failed")
        self.assertIn("transcripts", inspection["policy_error"])
        self.assertEqual(inspection["recent_failures"][-1]["operation"], "policy")

    def test_targets_limit_an_enforcement_run(self):
        first, second = self.quiet()
        with first, second:
            report = retention.enforce(self.database, targets=["reports"], now=NOW)
        self.assertNotIn("payloads", report)
        self.assertEqual(set(report["directories"]), {"reports"})
        self.assertEqual(len(self.remaining()), 6)
        self.assertTrue((self.state / "analysis/run-old").exists())
        self.assertFalse((self.state / "reports/run-old").exists())


class JournalTests(StateFixture):
    def record_outcome(self, **values):
        values = {"surface": "runtime", "operation": "payloads", "outcome": "failed", "reason": "denied", **values}
        retention.record_outcome(self.runtime, **values)

    def test_entries_carry_the_fields_needed_for_triage(self):
        self.record_outcome(context={"failures": [{"digest": "d", "error": "busy"}]}, now=NOW)
        (entry,) = self.journal()
        self.assertEqual(entry["at"], "2027-01-15T08:00:00+00:00")
        self.assertEqual((entry["surface"], entry["operation"], entry["outcome"], entry["reason"]),
                         ("runtime", "payloads", "failed", "denied"))
        self.assertEqual(entry["context"], {"failures": [{"digest": "d", "error": "busy"}]})
        self.assertEqual(os.stat(retention.journal_path(self.runtime)).st_mode & 0o777, 0o600)

    def test_a_repeated_outcome_is_counted_instead_of_appended(self):
        for index in range(50):
            self.record_outcome(now=NOW + index)
        (entry,) = self.journal()
        self.assertEqual(entry["occurrences"], 50)
        self.assertEqual(entry["at"], "2027-01-15T08:00:00+00:00")
        self.assertEqual(entry["last_at"], "2027-01-15T08:00:49+00:00")
        self.record_outcome(reason="another")
        self.record_outcome()
        self.assertEqual([item["occurrences"] for item in self.journal()], [50, 1, 1])

    def test_runs_that_removed_something_are_each_kept(self):
        for _ in range(3):
            self.record_outcome(outcome="completed", reason=None, removed=["a"], reclaimed_bytes=5)
        self.assertEqual(len(self.journal()), 3)

    def test_the_journal_is_bounded(self):
        for index in range(retention.JOURNAL_MAXIMUM_ENTRIES + 50):
            self.record_outcome(reason="failure " + str(index))
        entries = self.journal()
        self.assertLessEqual(len(entries), retention.JOURNAL_MAXIMUM_ENTRIES)
        self.assertEqual(entries[-1]["reason"], "failure " + str(retention.JOURNAL_MAXIMUM_ENTRIES + 49))

    def test_recording_never_raises_and_tolerates_a_damaged_journal(self):
        retention.record_outcome(self.state / "absent", surface="runtime", operation="payloads", outcome="failed")
        retention.journal_path(self.runtime).write_text("{damaged\n[1]\n")
        self.record_outcome()
        self.assertEqual(len(self.journal()), 1)
        self.assertEqual(sorted(entry.name for entry in self.runtime.iterdir()), ["payloads", "retention-journal.jsonl"])


class CommandTests(StateFixture):
    def setUp(self):
        super().setUp()
        folders = self.payload_series(6)
        self.serving(folders[5])
        write_file(self.state / "reports" / "run-old" / "evidence.log", 100, age_days=90)
        age_tree(self.state / "reports" / "run-old", 90)
        for target, value in (("read_process_table", QUIET), ("read_open_paths", [])):
            patcher = patch.object(retention, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(retention.time, "time", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def command(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = cli.main(["--db", str(self.database), "diagnostics", "retention", *arguments])
        return code, (json.loads(output.getvalue()) if output.getvalue() else None), errors.getvalue()

    def test_the_command_runs_in_the_caller_without_the_runtime_or_the_database(self):
        arguments = cli._parser().parse_args(["diagnostics", "retention"])
        self.assertTrue(runtime_requests.local_cli_command(arguments))
        errors = cli._parser().parse_args(["diagnostics", "errors"])
        self.assertFalse(runtime_requests.local_cli_command(errors))
        self.command()
        self.assertFalse(self.database.exists())

    def test_the_default_is_an_inspection_that_changes_nothing(self):
        before = snapshot(self.state)
        code, report, _ = self.command()
        self.assertEqual(code, 0)
        self.assertEqual(snapshot(self.state), before)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["payloads"]["removable"], [digest(3), digest(2), digest(1)])
        self.assertEqual(report["directories"]["reports"]["removable"], ["run-old"])
        self.assertEqual(report["reclaimable_bytes"], 130)

    def test_apply_removes_what_the_inspection_listed(self):
        code, report, _ = self.command("--apply")
        self.assertEqual(code, 0)
        self.assertFalse(report["dry_run"])
        self.assertEqual(report["reclaimed_bytes"], 130)
        self.assertEqual(self.remaining(), {digest(4), digest(5), digest(6)})
        self.assertFalse((self.state / "reports" / "run-old").exists())
        code, journal, _ = self.command("--journal")
        self.assertEqual([entry["surface"] for entry in journal["entries"]], ["command", "command"])

    def test_apply_can_be_limited_to_one_class(self):
        self.command("--apply", "--only", "reports")
        self.assertEqual(len(self.remaining()), 6)
        self.assertFalse((self.state / "reports" / "run-old").exists())
        code, _, errors = self.command("--only", "reports")
        self.assertEqual(code, 2)
        self.assertIn("--only applies to --apply", errors)

    def test_automatic_enforcement_is_switched_in_the_policy_file(self):
        code, report, _ = self.command("--automatic", "on")
        self.assertEqual(code, 0)
        self.assertTrue(report["policy"]["automatic"])
        self.assertTrue(report["dry_run"], "switching the policy does not itself remove anything")
        self.assertTrue((self.state / "reports" / "run-old").exists())
        self.assertTrue(json.loads(retention.policy_path(self.database).read_text())["automatic"])
        self.command("--automatic", "off")
        self.assertFalse(retention.load_policy(self.database)["automatic"])

    def test_an_invalid_policy_is_reported_as_a_command_error(self):
        retention.policy_path(self.database).write_text("{not json")
        code, _, errors = self.command("--automatic", "on")
        self.assertEqual(code, 2)
        self.assertIn("not valid JSON", errors)


if __name__ == "__main__":
    unittest.main()
