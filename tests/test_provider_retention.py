from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord import artifact_retention
from agent_coord import desktop_runtime as runtime
from agent_coord import provider_retention as retention
from agent_coord import runtime_update
from agent_coord.antigravity_skills import SkillContext, prepare_skills
from agent_coord.store import CoordinationStore

NOW = float(int(time.time()))
DAY = 86400


def native(index: int) -> str:
    return f"{index:08x}-0000-4000-8000-000000000000"


def set_age(path: Path, age_days: float) -> None:
    moment = NOW - age_days * DAY
    os.utime(path, (moment, moment), follow_symlinks=False)


def age_tree(path: Path, age_days: float) -> None:
    for parent, directories, files in os.walk(path):
        for name in (*directories, *files):
            set_age(Path(parent) / name, age_days)
    set_age(path, age_days)


class ProviderFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "agent-coord"
        self.state.mkdir()
        self.database = self.state / "state.sqlite3"
        self.store = CoordinationStore(self.database)
        self.runtime = artifact_retention.runtime_directory_path(self.database)
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.acp = retention.profile_directory(self.store)
        (self.acp / "brain").mkdir(parents=True)
        (self.acp / "conversations").mkdir()
        with self.store._connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS antigravity_sessions (thread_id TEXT PRIMARY KEY, native_id TEXT NOT NULL,"
                       " channel TEXT, native_session_id TEXT, turn_id TEXT, request_id TEXT, options_json TEXT,"
                       " pending_approvals_json TEXT)")

    # -- Builders --------------------------------------------------------------

    def thread(self, thread_id, native_id, *, attention="archived", updated_days=30, turn_active=False, state=None):
        self.store.register(session_id=thread_id, client="antigravity", cwd=str(self.root))
        with self.store._connection() as db:
            db.execute("UPDATE work_threads SET attention = ?, updated_at = ? WHERE thread_id = ?",
                       (attention, NOW - updated_days * DAY, thread_id))
            db.execute("UPDATE sessions SET turn_active = ? WHERE session_id = ?", (int(turn_active), thread_id))
            db.execute("INSERT OR REPLACE INTO antigravity_sessions (thread_id, native_id, native_session_id, options_json)"
                       " VALUES (?, ?, ?, ?)", (thread_id, native_id, native_id, json.dumps(state or {"cwd": "/w"})))

    def session(self, native_id, *, age_days=30, subagents=(), size=100):
        brain = self.acp / "brain" / native_id
        (brain / "scratch").mkdir(parents=True)
        (brain / "scratch" / "render.bin").write_bytes(b"x" * size)
        if subagents:
            directory = brain / ".system_generated" / "subagents"
            directory.mkdir(parents=True)
            for child in subagents:
                (directory / (child + ".json")).write_text("{}")
        for suffix, content in ((".db", b"d" * size), (".db-wal", b""), (".db-shm", b"s"), (".meta", b"{}")):
            (self.acp / "conversations" / (native_id + suffix)).write_bytes(content)
        age_tree(brain, age_days)
        for suffix in (".db", ".db-wal", ".db-shm", ".meta"):
            set_age(self.acp / "conversations" / (native_id + suffix), age_days)
        return brain

    def present(self, native_id):
        return ((self.acp / "brain" / native_id).exists(),
                (self.acp / "conversations" / (native_id + ".db")).exists())

    def row_state(self, thread_id):
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT * FROM antigravity_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
        return row, json.loads(row["options_json"])

    def prune(self, **options):
        options.setdefault("now", NOW)
        options.setdefault("open_paths", [])
        return retention.prune_sessions(self.store, self.runtime, **options)


class SessionRetentionTests(ProviderFixture):
    def test_an_archived_inactive_thread_is_retired_before_its_files_are_removed(self):
        self.thread("archived", native(1))
        self.session(native(1), size=5000)
        outcome = self.prune()
        self.assertEqual((outcome["status"], outcome["removed"]), ("completed", [native(1)]))
        self.assertGreaterEqual(outcome["reclaimed_bytes"], 10000)
        self.assertEqual(self.present(native(1)), (False, False))
        self.assertEqual(list((self.acp / "conversations").iterdir()), [])
        row, state = self.row_state("archived")
        self.assertEqual(state[retention.RETIRED_NATIVE_FIELD], native(1))
        self.assertEqual(retention.retired_native(row, state), NOW)
        self.assertEqual(state["cwd"], "/w")
        entry = artifact_retention.read_journal(self.runtime)[-1]
        self.assertEqual((entry["operation"], entry["outcome"], entry["removed"]),
                         ("antigravity-sessions", "completed", [native(1)]))

    def test_every_live_or_recent_condition_retains_the_session(self):
        cases = {
            "open": dict(attention="now"),
            "later": dict(attention="later"),
            "running": dict(turn_active=True),
            "recent-thread": dict(updated_days=13),
        }
        for index, (thread_id, options) in enumerate(cases.items(), start=1):
            self.thread(thread_id, native(index), **options)
            self.session(native(index))
        self.thread("recent-session", native(9))
        self.session(native(9), age_days=13)
        outcome = self.prune()
        self.assertEqual(outcome["removed"], [])
        reasons = {item["thread_id"]: item["retained_for"] for item in outcome["plan"]["sessions"]}
        self.assertIn("thread is not archived", reasons["open"])
        self.assertIn("thread is not archived", reasons["later"])
        self.assertIn("turn is running", reasons["running"])
        self.assertIn("active within 14 days", reasons["recent-thread"])
        self.assertIn("active within 14 days", reasons["recent-session"])
        for index in (1, 2, 3, 4, 9):
            self.assertEqual(self.present(native(index)), (True, True))
        self.assertNotIn(retention.RETIRED_NATIVE_FIELD, self.row_state("open")[1])

    def test_backup_renewed_sqlite_side_files_are_not_activity(self):
        self.thread("archived", native(1))
        self.session(native(1))
        for suffix in (".db-shm", ".db-wal"):
            set_age(self.acp / "conversations" / (native(1) + suffix), 0)
        self.assertEqual(self.prune()["removed"], [native(1)])

    def test_a_non_empty_write_ahead_log_is_activity(self):
        self.thread("archived", native(1))
        self.session(native(1))
        wal = self.acp / "conversations" / (native(1) + ".db-wal")
        wal.write_bytes(b"frames")
        set_age(wal, 1)
        self.assertEqual(self.prune()["removed"], [])

    def test_a_session_open_in_a_live_process_is_retained(self):
        self.thread("archived", native(1))
        brain = self.session(native(1))
        outcome = self.prune(open_paths=[str(brain / "scratch")])
        self.assertEqual(outcome["removed"], [])
        self.assertIn("open in a live process", outcome["plan"]["sessions"][0]["retained_for"])

    def test_unmapped_sessions_expire_after_seven_days(self):
        self.session(native(1), age_days=8)
        self.session(native(2), age_days=6)
        outcome = self.prune()
        self.assertEqual(outcome["removed"], [native(1)])
        self.assertEqual(self.present(native(2)), (True, True))

    def test_a_retained_session_keeps_its_subagents_transitively(self):
        self.thread("parent", native(1), attention="now")
        self.session(native(1), subagents=[native(2)])
        self.session(native(2), subagents=[native(3)])
        self.session(native(3))
        self.session(native(4))
        self.assertEqual(self.prune()["removed"], [native(4)])
        for index in (1, 2, 3):
            self.assertEqual(self.present(native(index)), (True, True))

    def test_a_thread_reopened_after_planning_keeps_its_session(self):
        self.thread("archived", native(1))
        self.session(native(1))
        plan = retention.plan_sessions
        def reopen_after_planning(*arguments, **options):
            result = plan(*arguments, **options)
            with self.store._connection() as db:
                db.execute("UPDATE work_threads SET attention = 'now' WHERE thread_id = 'archived'")
            return result
        with patch.object(retention, "plan_sessions", side_effect=reopen_after_planning):
            outcome = self.prune()
        self.assertEqual(outcome["removed"], [])
        self.assertEqual(self.present(native(1)), (True, True))
        self.assertNotIn(retention.RETIRED_NATIVE_FIELD, self.row_state("archived")[1])

    def test_an_interrupted_run_is_finished(self):
        self.thread("archived", native(1), updated_days=1,
                    state={retention.RETIRED_NATIVE_FIELD: native(1), retention.RETIRED_AT_FIELD: NOW - DAY})
        self.session(native(1), age_days=0)
        leftover = self.acp / "brain" / (retention.DISCARD_PREFIX + "old")
        leftover.mkdir()
        self.assertEqual(self.prune()["removed"], [native(1)])
        self.assertFalse(leftover.exists())

    def test_unreadable_thread_records_remove_nothing(self):
        self.session(native(1), age_days=60)
        with patch.object(retention, "_threads", side_effect=RuntimeError("locked")):
            outcome = self.prune()
        self.assertEqual((outcome["status"], outcome["removed"]), ("failed", []))
        self.assertIn("locked", outcome["reason"])
        self.assertEqual(self.present(native(1)), (True, True))

    def test_an_unavailable_open_file_table_removes_nothing(self):
        self.session(native(1), age_days=60)
        with patch.object(retention, "read_open_entries",
                          side_effect=artifact_retention.RetentionUnavailable("lsof failed")):
            outcome = self.prune(open_paths=None)
        self.assertEqual((outcome["status"], outcome["removed"]), ("failed", []))
        self.assertEqual(self.present(native(1)), (True, True))

    def test_only_native_session_names_are_candidates(self):
        (self.acp / "brain" / "notes").mkdir()
        (self.acp / "conversations" / "summary.db").write_bytes(b"x")
        age_tree(self.acp, 90)
        self.assertEqual(self.prune()["removed"], [])
        self.assertTrue((self.acp / "brain" / "notes").exists())
        self.assertTrue((self.acp / "conversations" / "summary.db").exists())

    def test_open_entries_are_read_without_walking_working_areas(self):
        completed = type("Completed", (), {"returncode": 0, "stdout": "p1\nn/x/brain/a\n", "stderr": ""})
        with patch.object(retention.subprocess, "run", return_value=completed) as run:
            self.assertEqual(retention.read_open_entries("/x/brain"), ["/x/brain/a"])
        self.assertIn("+d", run.call_args.args[0])
        failed = type("Completed", (), {"returncode": 1, "stdout": "", "stderr": "lsof: permission"})
        with patch.object(retention.subprocess, "run", return_value=failed):
            with self.assertRaises(artifact_retention.RetentionUnavailable):
                retention.read_open_entries("/x/brain")


class SkillRetentionTests(ProviderFixture):
    def setUp(self):
        super().setUp()
        self.home, self.workspace, self.bundle = (self.root / "home", self.root / "workspace",
                                                  self.root / "payload/skills")
        self.workspace.mkdir()
        self.skill("agent-coordination")
        self.snapshots = self.acp / "skill-snapshots"

    def skill(self, name, text="Coordinate."):
        path = self.bundle / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\nname: {name}\ndescription: {text}\n---\n")

    def prepare(self):
        return prepare_skills(self.store, self.workspace, home=self.home, bundled=self.bundle)

    def age_all(self, days):
        for entry in self.snapshots.iterdir():
            set_age(entry, days)

    def bundle_digest(self, context):
        return context.coordination_skill.parent.parent.name

    def prune(self, **options):
        options.setdefault("now", NOW)
        options.setdefault("open_paths", [])
        return retention.prune_skills(self.store, self.runtime, **options)

    def test_unused_snapshots_and_catalogs_are_removed_and_recent_ones_kept(self):
        old = self.prepare()
        self.skill("agent-coordination", "Changed.")
        self.age_all(8)
        current = self.prepare()
        set_age(current.catalog, 1)
        set_age(current.coordination_skill.parent.parent, 1)
        outcome = self.prune()
        self.assertEqual(outcome["status"], "completed")
        self.assertFalse(old.catalog.exists())
        self.assertFalse(old.coordination_skill.exists())
        self.assertTrue(current.available)
        self.assertEqual(artifact_retention.read_journal(self.runtime)[-1]["operation"], "antigravity-skills")

    def test_reuse_renews_the_last_use(self):
        context = self.prepare()
        self.age_all(30)
        self.assertEqual(self.prepare(), context)
        self.assertGreater(os.lstat(context.catalog).st_mtime, NOW)
        self.assertGreater(os.lstat(context.coordination_skill.parent.parent).st_mtime, NOW)

    def test_a_retained_conversations_context_and_catalog_keep_their_snapshots(self):
        context = self.prepare()
        self.age_all(30)
        self.thread("open", native(1), attention="now",
                    state={"cwd": "/w", retention.SKILL_CONTEXT_FIELD: context.record()})
        self.thread("archived", native(2), state={"cwd": "/w", retention.SKILL_CONTEXT_FIELD: {
            "coordination_skill": str(self.snapshots / ("f" * 64) / "agent-coordination/SKILL.md"),
            "catalog": str(self.snapshots / ("catalog-" + "f" * 64 + ".txt"))}})
        outcome = self.prune()
        kept = {context.catalog.name, self.bundle_digest(context), "f" * 64}
        self.assertFalse(kept & set(outcome["removed"]))
        self.assertTrue(context.available)

    def test_an_archived_conversations_context_does_not_retain_snapshots(self):
        context = self.prepare()
        self.age_all(30)
        self.thread("archived", native(1), state={"cwd": "/w", retention.SKILL_CONTEXT_FIELD: context.record()})
        self.prune()
        self.assertFalse(context.available)

    def test_a_running_turn_without_a_recorded_context_defers_removal(self):
        context = self.prepare()
        self.age_all(30)
        self.thread("running", native(1), attention="now", turn_active=True)
        outcome = self.prune()
        self.assertEqual((outcome["status"], outcome["removed"]), ("skipped", []))
        self.assertTrue(context.available)

    def test_an_entry_used_while_it_is_being_removed_is_restored(self):
        context = self.prepare()
        self.age_all(30)
        stale = retention.plan_skills(self.store, now=NOW, open_paths=[])
        self.assertIn(context.catalog.name, stale["removable"])
        os.utime(context.catalog)
        os.utime(context.coordination_skill.parent.parent)
        with patch.object(retention, "plan_skills", return_value=stale):
            outcome = self.prune()
        self.assertFalse({context.catalog.name, self.bundle_digest(context)} & set(outcome["removed"]))
        self.assertTrue(context.available)

    def test_a_removed_snapshot_is_published_again_on_next_use(self):
        context = self.prepare()
        self.age_all(30)
        self.prune()
        self.assertFalse(context.available)
        self.assertEqual(self.prepare(), context)
        self.assertTrue(context.available)

    def test_crash_leftovers_expire_after_a_day(self):
        self.prepare()
        leftover = self.snapshots / ".staging-abc123"
        (leftover / "skills").mkdir(parents=True)
        set_age(leftover, 2)
        fresh = self.snapshots / "tmpfresh01"
        fresh.mkdir()
        set_age(fresh, 0.5)
        unrelated = self.snapshots / "notes.txt"
        unrelated.write_text("keep")
        set_age(unrelated, 90)
        self.prune()
        self.assertFalse(leftover.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(unrelated.exists())

    def test_skill_context_records_round_trip_and_reject_malformed_values(self):
        context = self.prepare()
        self.assertEqual(SkillContext.from_record(context.record()), context)
        for value in (None, [], {"catalog": "x"}, {"catalog": 1, "coordination_skill": "y"}):
            self.assertIsNone(SkillContext.from_record(value))


class ProviderEntryPointTests(ProviderFixture):
    def test_sessions_are_pruned_before_snapshots_under_the_shared_lock(self):
        order = []
        with patch.object(retention, "prune_sessions", side_effect=lambda *a, **k: order.append("sessions") or
                          {"reclaimed_bytes": 1}), \
                patch.object(retention, "prune_skills", side_effect=lambda *a, **k: order.append("skills") or
                             {"reclaimed_bytes": 2}):
            report = retention.enforce(self.store, self.runtime)
        self.assertEqual((order, report["reclaimed_bytes"]), (["sessions", "skills"], 3))

    def test_a_concurrent_retention_run_defers(self):
        guard = artifact_retention._exclusive_lock(self.runtime / "retention.lock")
        self.addCleanup(os.close, guard)
        with patch.object(retention, "prune_sessions") as prune:
            report = retention.enforce(self.store, self.runtime)
        prune.assert_not_called()
        self.assertEqual(report["status"], "skipped")

    def test_the_automatic_run_never_raises_and_journals_its_failure(self):
        with patch.object(retention, "enforce", side_effect=RuntimeError("unexpected")):
            self.assertIsNone(retention.run_automatic(self.store, self.database))
        entry = artifact_retention.read_journal(self.runtime)[-1]
        self.assertEqual((entry["operation"], entry["outcome"]), ("provider-retention", "failed"))

    def test_retired_native_matches_only_the_current_session(self):
        row = {"native_id": "a", "native_session_id": "b"}
        self.assertEqual(retention.retired_native(row, {retention.RETIRED_NATIVE_FIELD: "b",
                                                        retention.RETIRED_AT_FIELD: 5}), 5.0)
        self.assertIsNone(retention.retired_native(row, {retention.RETIRED_NATIVE_FIELD: "a"}))
        self.assertIsNone(retention.retired_native(None, {}))
        notice = retention.retired_session_notice("thread-1", NOW)
        self.assertIn("agent-coord activity history --thread-id thread-1", notice)


class UpdateBackupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve()

    def backup(self, update_id="u", *, phase="committed", settled_hours=2):
        for name in runtime_update.BACKUP_FILES[:3]:
            (self.directory / name).write_bytes(b"x" * 4096)
        runtime.atomic_json(self.directory / "update-backup.json", {"id": update_id, "schema": None, "cloned": True})
        runtime.atomic_json(self.directory / "update.json", {"id": "u", "phase": phase,
                                                             "updated_at": NOW - settled_hours * 3600})

    def remaining(self):
        return sorted(name for name in runtime_update.BACKUP_FILES if (self.directory / name).exists())

    def test_a_settled_update_releases_its_snapshot_after_an_hour(self):
        for phase in ("committed", "rolled-back"):
            self.backup(phase=phase)
            preview = runtime_update.discard_settled_backup(self.directory, now=NOW, dry_run=True)
            self.assertEqual(preview["status"], "removable")
            self.assertEqual(len(self.remaining()), 4)
            outcome = runtime_update.discard_settled_backup(self.directory, now=NOW)
            self.assertEqual(outcome["status"], "removed")
            self.assertEqual(outcome["removed"][-1], "update-backup.json")
            self.assertEqual(self.remaining(), [])

    def test_the_snapshot_is_kept_while_it_can_still_be_restored(self):
        cases = [dict(phase="trial"), dict(phase="prepared"), dict(phase="failed"), dict(update_id="other"),
                 dict(settled_hours=0.5)]
        for case in cases:
            self.backup(**case)
            outcome = runtime_update.discard_settled_backup(self.directory, now=NOW)
            self.assertEqual(outcome["status"], "retained", case)
            self.assertEqual(len(self.remaining()), 4, case)
        self.assertEqual(outcome["due_at"], NOW - 0.5 * 3600 + runtime_update.BACKUP_RETENTION_SECONDS)

    def test_an_update_that_begins_during_removal_stops_it(self):
        self.backup()
        unlink, began = Path.unlink, []
        def begin_update(path, *arguments, **options):
            unlink(path, *arguments, **options)
            if not began:
                began.append(path)
                runtime.atomic_json(self.directory / "update.json", {"id": "next", "phase": "accepted"})
        with patch.object(Path, "unlink", begin_update):
            outcome = runtime_update.discard_settled_backup(self.directory, now=NOW)
        self.assertEqual(outcome["status"], "retained")
        self.assertIn("update-backup.json", self.remaining())

    def test_an_absent_snapshot_is_reported(self):
        self.assertEqual(runtime_update.discard_settled_backup(self.directory)["status"], "absent")


class ProviderCommandTests(ProviderFixture):
    def setUp(self):
        super().setUp()
        self.thread("archived", native(1))
        self.session(native(1))
        self.session(native(2), age_days=1)
        for target, value in (("read_open_entries", []),):
            patcher = patch.object(retention, target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(artifact_retention, "read_process_table", return_value="")
        patcher.start()
        self.addCleanup(patcher.stop)

    def command(self, *arguments):
        import contextlib, io
        from agent_coord import cli
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(["--db", str(self.database), "diagnostics", "retention", *arguments])
        return code, json.loads(output.getvalue())

    def test_inspection_lists_provider_state_and_changes_nothing(self):
        code, report = self.command()
        self.assertEqual(code, 0)
        sessions = report["provider"]["antigravity-sessions"]
        self.assertEqual(sessions["removable"], [native(1)])
        self.assertEqual(report["update_backup"]["status"], "absent")
        self.assertGreater(report["reclaimable_bytes"], 0)
        self.assertEqual(self.present(native(1)), (True, True))

    def test_apply_can_be_limited_to_provider_sessions(self):
        code, report = self.command("--apply", "--only", "antigravity-sessions")
        self.assertEqual(code, 0)
        self.assertEqual(report["provider"]["antigravity-sessions"]["removed"], [native(1)])
        self.assertNotIn("antigravity-skills", report["provider"])
        self.assertNotIn("payloads", report)
        self.assertEqual(self.present(native(1)), (False, False))
        self.assertEqual(self.present(native(2)), (True, True))


class RuntimeProviderScheduleTests(ProviderFixture):
    def test_the_runtime_journals_the_snapshot_and_runs_provider_retention(self):
        instance = runtime.Runtime(self.database, self.runtime / "payloads" / ("a" * 64), owner_fd=None)
        instance.server = type("Server", (), {"browser_sessions": type("Sessions", (), {"store": self.store})()})()
        removed = {"status": "removed", "reason": None, "removed": ["update-backup.sqlite3"], "reclaimed_bytes": 7}
        with patch.object(runtime_update, "discard_settled_backup", return_value=removed), \
                patch.object(retention, "run_automatic") as automatic:
            self.assertIsNone(instance._retain_provider_state())
        automatic.assert_called_once_with(self.store, instance.database)
        entry = artifact_retention.read_journal(self.runtime)[-1]
        self.assertEqual((entry["operation"], entry["outcome"], entry["reclaimed_bytes"]),
                         ("update-backup", "completed", 7))

    def test_a_snapshot_that_becomes_removable_soon_shortens_the_next_wait(self):
        instance = runtime.Runtime(self.database, self.runtime / "payloads" / ("a" * 64), owner_fd=None)
        waits = []
        with patch.object(artifact_retention, "run_automatic", return_value={"payloads": {"status": "completed"}}), \
                patch.object(instance, "_retain_provider_state", return_value=runtime.time.time() + 1800), \
                patch.object(instance.stopping, "wait", side_effect=lambda seconds: waits.append(seconds) or True):
            instance._retain_artifacts()
        self.assertLess(waits[0], 1801)
        self.assertGreater(waits[0], 1700)


if __name__ == "__main__":
    unittest.main()
