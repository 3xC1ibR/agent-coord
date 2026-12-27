from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

import test_codex_app_server
from agent_coord import session_close
from agent_coord.store import CoordinationError

ROLLOUT_MISSING = "no rollout found for thread id "


# A history read lists the turns, then fetches the newest page.
HISTORY_PAGES = ["thread/turns/list", "thread/turns/list"]


class ArchivedRolloutDiscoveryTests(unittest.TestCase):
    def test_plain_and_compressed_archived_rollouts_are_found_only_under_archived_sessions(self):
        plain, compressed, open_only, absent = (str(uuid.uuid4()) for _ in range(4))
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"CODEX_HOME": home}):
            archived = Path(home, "archived_sessions", "2026", "12", "11")
            archived.mkdir(parents=True)
            (archived / f"rollout-2026-12-11T01-02-03-{plain}.jsonl").write_text("{}\n")
            (archived / f"rollout-2026-12-11T01-02-03-{compressed}.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfd")
            sessions = Path(home, "sessions", "2026", "12", "11")
            sessions.mkdir(parents=True)
            (sessions / f"rollout-2026-12-11T01-02-03-{open_only}.jsonl").write_text("{}\n")
            self.assertTrue(session_close.rollout_is_archived(plain))
            self.assertTrue(session_close.rollout_is_archived(compressed))
            self.assertFalse(session_close.rollout_is_archived(open_only))
            self.assertFalse(session_close.rollout_is_archived(absent))
            # Only a native identifier is searched for; a pattern is never built from other text.
            for invalid in ("*", "thread-1", "", None, 7):
                self.assertFalse(session_close.rollout_is_archived(invalid))
            missing = CoordinationError(f"Failed to resume: No rollout found for thread id {plain}")
            self.assertTrue(session_close.archived_rollout_reported_missing(missing, plain))
            self.assertFalse(session_close.archived_rollout_reported_missing(missing, absent))
            self.assertFalse(session_close.archived_rollout_reported_missing(CoordinationError("Provider unavailable."), plain))
            timeout = CoordinationError("Codex did not respond to thread/archive; refresh before retrying.")
            # The files above carry no session metadata, so filename evidence
            # alone is never a fresh receipt; the dated cases live below.
            self.assertFalse(session_close.archived_rollout_after_archive_timeout(timeout, plain, since=0))
            self.assertFalse(session_close.archived_rollout_after_archive_timeout(timeout, absent, since=0))
            self.assertFalse(session_close.archived_rollout_after_archive_timeout(timeout, open_only, since=0))
            self.assertFalse(session_close.archived_rollout_after_archive_timeout(
                CoordinationError("Codex did not respond to thread/read; refresh before retrying."), plain, since=0))
            self.assertFalse(session_close.archived_rollout_after_archive_timeout(
                CoordinationError("Shutdown failed"), plain, since=0))
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"CODEX_HOME": home}):
            self.assertFalse(session_close.rollout_is_archived(plain))


    def test_fresh_archived_rollout_evidence_requires_current_validated_native_file(self):
        thread_id, other_id = str(uuid.uuid4()), str(uuid.uuid4())
        timeout = CoordinationError("Codex did not respond to thread/archive; refresh before retrying.")
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"CODEX_HOME": home}):
            archived_dir = Path(home, "archived_sessions", "2026", "12", "18")
            open_dir = Path(home, "sessions", "2026", "12", "18")
            archived_dir.mkdir(parents=True)
            open_dir.mkdir(parents=True)
            name = f"rollout-2026-12-18T01-02-03-{thread_id}.jsonl"

            def write(folder, identity):
                (folder / f"rollout-2026-12-18T01-02-03-{thread_id}.jsonl").write_text(
                    json.dumps({"type": "session_meta", "payload": {"id": identity}}) + "\n")

            # Stale: the archived file predates the request that timed out.
            write(archived_dir, thread_id)
            self.assertFalse(session_close.archived_rollout_after_archive_timeout(
                timeout, thread_id, since=time.time() + 60))
            # Fresh: moved after the request started, validated, unambiguous.
            since = time.time() - 60
            self.assertTrue(session_close.archived_rollout_after_archive_timeout(
                timeout, thread_id, since=since))
            # Conflicting open copy: same thread still held open.
            write(open_dir, thread_id)
            self.assertFalse(session_close.archived_rollout_after_archive_timeout(
                timeout, thread_id, since=since))
            (open_dir / name).unlink()
            # Ambiguous: a second archived copy.
            (archived_dir / f"rollout-2026-12-18T01-02-04-{thread_id}.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"id": thread_id}}) + "\n")
            self.assertFalse(session_close.archived_rollout_after_archive_timeout(
                timeout, thread_id, since=since))
            (archived_dir / f"rollout-2026-12-18T01-02-04-{thread_id}.jsonl").unlink()
            # Filename match with another thread's metadata is not evidence.
            write(archived_dir, other_id)
            self.assertFalse(session_close.archived_rollout_after_archive_timeout(
                timeout, thread_id, since=since))


class ArchivedRolloutRecoveryTests(unittest.TestCase):
    setUp = test_codex_app_server.BrowserSessionTests.setUp
    create = test_codex_app_server.BrowserSessionTests.create

    def archived_by_codex(self, thread_id, *, held=True):
        """Codex holds the rollout archived: open-session requests report none until it is restored."""
        state = {"archived": True}
        original = self.sessions.rpc.request
        def request(method, params=None):
            if (params or {}).get("threadId") == thread_id:
                if method == "thread/unarchive":
                    self.sessions.rpc.calls.append((method, params))
                    state["archived"] = False
                    return {}
                if state["archived"] and method in {"thread/archive", "thread/resume", "thread/read"}:
                    self.sessions.rpc.calls.append((method, params))
                    raise CoordinationError(ROLLOUT_MISSING + thread_id)
                if method == "thread/archive":
                    state["archived"] = True
            return original(method, params)
        for replacement in (patch.object(self.sessions.rpc, "request", side_effect=request),
                            patch.object(session_close, "rollout_is_archived",
                                         side_effect=lambda identity: held and identity == thread_id and state["archived"])):
            replacement.start()
            self.addCleanup(replacement.stop)
        return state

    def methods(self, thread_id, since=0):
        return [method for method, params in self.sessions.rpc.calls[since:]
                if params.get("threadId") == thread_id and method.startswith("thread/")]

    def record_archived(self, thread_id):
        with self.store.reading(), self.store._connection() as db:
            return db.execute("SELECT archived FROM browser_sessions WHERE thread_id = ?", (thread_id,)).fetchone()[0]

    def test_close_completes_when_codex_already_archived_the_rollout(self):
        thread_id = self.create()
        self.archived_by_codex(thread_id)
        closed = self.sessions.close_work_thread(thread_id)
        self.assertEqual(closed["attention"], "archived")
        self.assertEqual(self.record_archived(thread_id), 1)
        self.assertNotIn(thread_id, self.sessions.loaded)
        self.assertEqual(self.methods(thread_id).count("thread/archive"), 1)
        # The reconciled record makes a repeated close a no-op.
        self.sessions.close_work_thread(thread_id)
        self.assertEqual(self.methods(thread_id).count("thread/archive"), 1)

    def create_uuid(self):
        """Create a browser session whose thread id is a native Codex UUID."""
        rpc, original = self.sessions.rpc, self.sessions.rpc.request
        def request(method, params=None):
            if method == "thread/start":
                rpc.calls.append((method, params))
                thread_id = str(uuid.uuid4())
                rpc.threads[thread_id] = {"id": thread_id, "cwd": params["cwd"], "turns": []}
                settings = rpc.settings.setdefault(thread_id, {"model": "available-model", "reasoningEffort": "medium"})
                return {"thread": {"id": thread_id, "cwd": params["cwd"], "turns": []}, **settings}
            return original(method, params)
        with patch.object(rpc, "request", side_effect=request):
            return self.create()

    def archive_timeout_after_native_archive(self, thread_id, *, mode="fresh", reactivate=False, queue_new=False,
                                             event=None, reopen=False,
                                             error="Codex did not respond to thread/archive; refresh before retrying."):
        """Real rollout files; Codex's archive acknowledgement then times out.

        ``fresh`` renames the open rollout into ``archived_sessions/`` during
        the request, ``stale`` leaves an archive that predates it, ``conflict``
        keeps an open copy beside the fresh archive, and ``none`` moves
        nothing. ``event`` delivers a provider notification during the
        request, ``reopen`` restores the rollout to ``sessions/`` after the
        archive, and ``error`` is the failure the request reports. The
        rollout predicate itself is never mocked.
        """
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, {"CODEX_HOME": home.name})
        environment.start()
        self.addCleanup(environment.stop)
        name = f"rollout-2026-12-18T01-02-03-{thread_id}.jsonl"
        content = json.dumps({"type": "session_meta", "payload": {"id": thread_id}}) + "\n"
        open_path = Path(home.name, "sessions", "2026", "12", "18", name)
        archived_path = Path(home.name, "archived_sessions", "2026", "12", "18", name)
        open_path.parent.mkdir(parents=True)
        archived_path.parent.mkdir(parents=True)
        if mode == "stale":
            archived_path.write_text(content)
            # Older than the allowance for coarse kernel timestamps.
            time.sleep(session_close.TIMESTAMP_GRANULARITY_SECONDS * 2)
        else:
            open_path.write_text(content)
        original = self.sessions.rpc.request
        def request(method, params=None):
            if (params or {}).get("threadId") == thread_id and method == "thread/archive":
                self.sessions.rpc.calls.append((method, params))
                if mode == "fresh":
                    open_path.rename(archived_path)
                elif mode == "conflict":
                    archived_path.write_text(content)
                if reactivate:
                    self.sessions.active[thread_id] = "newer-turn"
                    self.addCleanup(self.sessions.active.pop, thread_id, None)
                if queue_new:
                    with self.store._connection() as db:
                        db.execute("""INSERT INTO browser_message_queue
                            (id, thread_id, message, state, error, owner, created_at, images_json, mentions_json)
                            VALUES (?, ?, 'Later input', 'queued', NULL, ?, ?, '[]', '[]')""",
                                   (str(uuid.uuid4()), thread_id, self.sessions.queue.owner, time.time()))
                if reopen:
                    archived_path.rename(open_path)
                if event is not None:
                    self.sessions._event({"method": event, "params": {"threadId": thread_id}})
                raise CoordinationError(error)
            return original(method, params)
        replacement = patch.object(self.sessions.rpc, "request", side_effect=request)
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_close_completes_when_archive_acknowledgement_is_lost_after_native_archive(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id)
        closed = self.sessions.close_work_thread(thread_id)
        self.assertEqual(closed["attention"], "archived")
        self.assertEqual(self.record_archived(thread_id), 1)
        self.assertNotIn(thread_id, self.sessions.loaded)
        # No replay, unarchive, resume or start follows the reconciliation.
        self.assertEqual(self.methods(thread_id), ["thread/archive"])
        # The reconciled record makes a repeated close a no-op.
        self.sessions.close_work_thread(thread_id)
        self.assertEqual(self.methods(thread_id), ["thread/archive"])

    def test_archiving_from_session_settings_completes_when_archive_acknowledgement_is_lost(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id)
        record = self.sessions.update(thread_id, {"archived": True})
        self.assertTrue(record["archived"])
        self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "archived")
        self.assertEqual(self.store.get_session(thread_id)["presence"], "offline")
        self.assertEqual(self.methods(thread_id), ["thread/archive"])
        # A repeated settings archive is likewise a no-op.
        self.sessions.update(thread_id, {"archived": True})
        self.assertEqual(self.methods(thread_id), ["thread/archive"])

    def test_archive_timeout_without_an_archived_rollout_keeps_the_thread_open(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id, mode="none")
        for close in (lambda: self.sessions.close_work_thread(thread_id),
                      lambda: self.sessions.update(thread_id, {"archived": True})):
            with self.assertRaisesRegex(CoordinationError, "did not respond to thread/archive"):
                close()
            self.assertEqual(self.record_archived(thread_id), 0)
            self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "now")

    def test_archive_timeout_with_newer_activity_keeps_the_thread_open(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id, reactivate=True)
        with self.assertRaisesRegex(CoordinationError, "did not respond to thread/archive"):
            self.sessions.close_work_thread(thread_id)
        self.assertEqual(self.record_archived(thread_id), 0)
        self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "now")

    def test_archive_timeout_with_stale_preexisting_archive_keeps_the_thread_open(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id, mode="stale")
        for close in (lambda: self.sessions.close_work_thread(thread_id),
                      lambda: self.sessions.update(thread_id, {"archived": True})):
            with self.assertRaisesRegex(CoordinationError, "did not respond to thread/archive"):
                close()
            self.assertEqual(self.record_archived(thread_id), 0)
            self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "now")
        self.assertEqual(set(self.methods(thread_id)), {"thread/archive"})

    def test_archive_timeout_with_conflicting_open_rollout_keeps_the_thread_open(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id, mode="conflict")
        with self.assertRaisesRegex(CoordinationError, "did not respond to thread/archive"):
            self.sessions.close_work_thread(thread_id)
        self.assertEqual(self.record_archived(thread_id), 0)
        self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "now")

    def test_archive_timeout_with_newly_queued_input_keeps_the_thread_open(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id, queue_new=True)
        with self.assertRaisesRegex(CoordinationError, "did not respond to thread/archive"):
            self.sessions.close_work_thread(thread_id)
        self.assertEqual(self.record_archived(thread_id), 0)
        self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "now")

    def assert_close_fails_closed(self, thread_id, pattern="did not respond to thread/archive"):
        with self.assertRaisesRegex(CoordinationError, pattern):
            self.sessions.close_work_thread(thread_id)
        self.assertEqual(self.record_archived(thread_id), 0)
        self.assertNotEqual(self.sessions.work_thread(thread_id)["attention"], "archived")
        # The failure is reported once; nothing replays, starts, resumes or unarchives.
        self.assertEqual(self.methods(thread_id), ["thread/archive"])

    def test_archive_timeout_with_thread_closed_during_the_request_keeps_the_record_open(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id, event="thread/closed")
        self.assert_close_fails_closed(thread_id)

    def test_archive_timeout_with_bridge_disconnect_during_the_request_keeps_the_record_open(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id, event="bridge/disconnected")
        self.assert_close_fails_closed(thread_id)

    def test_archive_disconnect_error_with_fresh_archive_keeps_the_record_open(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id, error="Codex app-server disconnected.")
        self.assert_close_fails_closed(thread_id, "disconnected")

    def test_archive_timeout_with_reopen_after_native_archive_keeps_the_record_open(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id, reopen=True)
        self.assert_close_fails_closed(thread_id)

    def test_archive_timeout_with_new_input_from_settings_keeps_the_record_open(self):
        thread_id = self.create_uuid()
        self.archive_timeout_after_native_archive(thread_id, queue_new=True)
        with self.assertRaisesRegex(CoordinationError, "did not respond to thread/archive"):
            self.sessions.update(thread_id, {"archived": True})
        self.assertEqual(self.record_archived(thread_id), 0)
        self.assertEqual(self.methods(thread_id), ["thread/archive"])

    def test_archiving_from_session_settings_completes_when_codex_already_archived_the_rollout(self):
        thread_id = self.create()
        self.archived_by_codex(thread_id)
        record = self.sessions.update(thread_id, {"archived": True})
        self.assertTrue(record["archived"])
        self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "archived")
        self.assertEqual(self.store.get_session(thread_id)["presence"], "offline")

    def test_archive_failure_without_an_archived_rollout_keeps_the_thread_open(self):
        thread_id = self.create()
        self.archived_by_codex(thread_id, held=False)
        for close in (lambda: self.sessions.close_work_thread(thread_id),
                      lambda: self.sessions.update(thread_id, {"archived": True})):
            with self.assertRaisesRegex(CoordinationError, ROLLOUT_MISSING):
                close()
            self.assertEqual(self.record_archived(thread_id), 0)
            self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "now")

    def test_resume_restores_a_rollout_codex_archived_and_retries_once(self):
        thread_id = self.create()
        self.sessions.rpc.fast_turn = True
        self.sessions.send(thread_id, {"message": "Earlier work."})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread_id))
        self.sessions.loaded.discard(thread_id)
        state = self.archived_by_codex(thread_id)
        since = len(self.sessions.rpc.calls)
        self.sessions.send(thread_id, {"message": "Continue."})
        self.assertEqual(self.methods(thread_id, since)[:3], ["thread/resume", "thread/unarchive", "thread/resume"])
        self.assertFalse(state["archived"])
        self.assertEqual(self.record_archived(thread_id), 0)
        self.assertIn(thread_id, self.sessions.loaded)
        self.assertEqual(len(self.sessions.rpc.threads[thread_id]["turns"]), 2)

    def test_resume_failure_without_an_archived_rollout_is_reported_unchanged(self):
        thread_id = self.create()
        self.sessions.loaded.discard(thread_id)
        self.archived_by_codex(thread_id, held=False)
        since = len(self.sessions.rpc.calls)
        with self.assertRaisesRegex(CoordinationError, ROLLOUT_MISSING):
            self.sessions.send(thread_id, {"message": "Continue."})
        self.assertEqual(self.methods(thread_id, since), ["thread/resume"])
        self.assertNotIn(thread_id, self.sessions.loaded)

    def test_resume_is_retried_only_once(self):
        thread_id = self.create()
        self.sessions.loaded.discard(thread_id)
        original = self.sessions.rpc.request
        def request(method, params=None):
            if method == "thread/resume":
                self.sessions.rpc.calls.append((method, params))
                raise CoordinationError(ROLLOUT_MISSING + thread_id)
            return original(method, params)
        with patch.object(self.sessions.rpc, "request", side_effect=request), \
                patch.object(session_close, "rollout_is_archived", return_value=True):
            with self.assertRaisesRegex(CoordinationError, ROLLOUT_MISSING):
                self.sessions.send(thread_id, {"message": "Continue."})
        self.assertEqual(self.methods(thread_id), ["thread/resume", "thread/unarchive", "thread/resume"])

    def test_history_read_restores_the_rollout_of_an_open_conversation(self):
        thread_id = self.create()
        self.sessions.rpc.fast_turn = True
        self.sessions.send(thread_id, {"message": "Earlier work."})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread_id))
        state = self.archived_by_codex(thread_id)
        since = len(self.sessions.rpc.calls)
        thread = self.sessions._read_thread(thread_id)
        self.assertEqual(len(thread["turns"]), 1)
        self.assertEqual(self.methods(thread_id, since), ["thread/read", "thread/unarchive", "thread/read", *HISTORY_PAGES])
        self.assertFalse(state["archived"])

    def test_stored_history_read_restores_the_rollout_on_the_history_connection(self):
        thread_id = self.create()
        self.sessions.rpc.fast_turn = True
        self.sessions.send(thread_id, {"message": "Earlier work."})
        history = test_codex_app_server.FakeCodex(self.store, lambda event: None)
        history.threads = self.sessions.rpc.threads
        self.sessions.history_rpc = history
        archived, original = [True], history.request
        def request(method, params=None):
            if method == "thread/unarchive":
                archived[0] = False
            elif archived[0] and method == "thread/read":
                history.calls.append((method, params))
                raise CoordinationError(ROLLOUT_MISSING + thread_id)
            return original(method, params)
        with patch.object(history, "request", side_effect=request), \
                patch.object(session_close, "rollout_is_archived", return_value=True):
            self.assertEqual(len(self.sessions._stored_thread(thread_id)["turns"]), 1)
        self.assertEqual([method for method, _ in history.calls], ["thread/read", "thread/unarchive", "thread/read", *HISTORY_PAGES])
        self.assertIs(self.sessions.history_rpc, history)

    def test_history_read_leaves_a_closed_conversation_archived(self):
        thread_id = self.create()
        self.sessions.rpc.fast_turn = True
        self.sessions.send(thread_id, {"message": "Earlier work."})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread_id))
        self.sessions.close_work_thread(thread_id)
        self.assertEqual(self.record_archived(thread_id), 1)
        state = self.archived_by_codex(thread_id)
        since = len(self.sessions.rpc.calls)
        thread = self.sessions._read_thread(thread_id)
        self.assertEqual(len(thread["turns"]), 1)
        self.assertEqual(self.methods(thread_id, since), ["thread/read", "thread/unarchive", "thread/read", *HISTORY_PAGES, "thread/archive"])
        self.assertTrue(state["archived"])
        self.assertEqual(self.record_archived(thread_id), 1)

    def test_history_read_failure_without_an_archived_rollout_is_reported_unchanged(self):
        thread_id = self.create()
        self.archived_by_codex(thread_id, held=False)
        since = len(self.sessions.rpc.calls)
        with self.assertRaisesRegex(CoordinationError, ROLLOUT_MISSING):
            self.sessions._read_thread(thread_id)
        self.assertEqual(self.methods(thread_id, since), ["thread/read"])


if __name__ == "__main__":
    unittest.main()
