"""Deferred checkpoint history, abridged small timelines and stamp-based 304 revalidation of a conversation open."""
from __future__ import annotations

import gzip
import json
import re
import sys
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord.app_control import AppControlWorker
from test_conversation_open import ConversationOpenFixture

TABLE_PATTERN = re.compile(r"\b(?:FROM|JOIN|INTO|UPDATE)\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)


def saved_turns(count: int, *, prefix: str = "turn") -> list[dict]:
    return [
        {
            "id": f"{prefix}-{index}",
            "status": "completed",
            "items": [
                {"id": f"u-{prefix}-{index}", "type": "userMessage", "content": [{"type": "text", "text": f"Q {index}"}]},
                {"id": f"a-{prefix}-{index}", "type": "agentMessage", "text": f"A {index}"},
            ],
        }
        for index in range(count)
    ]


class ConversationOpenRevalidationFixture(ConversationOpenFixture):
    def setUp(self) -> None:
        super().setUp()
        # The fixture's provider never completes a turn, so the watchdog keeps
        # every thread's progress clock and its snapshot counts quiet_seconds
        # upward once a second; a completed turn drops that state in production.
        # The pinned clock keeps a settled body identical across requests on a
        # slow host, where two requests can straddle a second boundary.
        watchdog = self.sessions.watchdog
        patcher = patch.object(watchdog, "clock", return_value=watchdog.clock())
        patcher.start()
        self.addCleanup(patcher.stop)
        # The inbox wake worker would start an automatic turn on the parent a
        # few seconds after a worker's report arrives. That turn is a real
        # change and keeps the conversation ineligible while it runs, so these
        # tests leave the inbox unwoken and drive every change themselves.
        self.sessions.inbox_wake.close()

    def open(self, thread_id: str, *, tag: str | None = None, query: str = "?view=recent", headers=None):
        request_headers = dict(headers or {})
        if tag:
            request_headers["If-None-Match"] = tag
        req = urllib.request.Request(self.url + f"/api/browser/conversations/{thread_id}/open{query}", headers=request_headers)
        try:
            response = urllib.request.urlopen(req, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            body = response.read()
            return response.status, response.headers.get("ETag"), body

    def counting_builds(self):
        """Patch the composite build so a test can count how often a request built the payload."""
        original = self.sessions.open_conversation
        calls = []

        def counted(*args, **kwargs):
            calls.append(args[0])
            return original(*args, **kwargs)

        return patch.object(self.sessions, "open_conversation", counted), calls

    def settled_conversation(self, *, turns: int = 6) -> tuple[str, str]:
        parent = self.sessions.create({"name": "Settled coordinator"})["session"]["thread_id"]
        control_worker = AppControlWorker(self.sessions)
        self.addCleanup(control_worker.close)
        request = control_worker.control.request(
            "create", parent, {"cwd": str(self.root), "prompt": "Worker assignment.", "mode": "orchestration"})
        control_worker.process_once()
        child = control_worker.control.status(request["request_id"])["thread_id"]
        self.store.threads.checkpoint(parent, {"phase": "implementation", "summary": "First checkpoint."})
        self.store.threads.checkpoint(parent, {"phase": "validation", "summary": "Second checkpoint."})
        self.store.threads.add_link(parent, {"kind": "pull_request", "label": "Review", "target": "https://example.test/pr/1"})
        self.store.send_message(sender_session_id=child, recipient_session_id=parent, body="Worker report.")
        self.sessions._remember_thread({"id": parent, "turns": saved_turns(turns), "status": {"type": "idle"}})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=parent))
        return parent, child


class DeferredCheckpointHistoryTests(ConversationOpenRevalidationFixture):
    def test_recent_open_carries_the_count_and_the_route_returns_the_complete_history(self) -> None:
        parent, child = self.settled_conversation()
        self.store.threads.checkpoint(parent, {"phase": "finished", "summary": "Third checkpoint.",
                                               "next_step": {"actor": "user", "action": "Review the result."}})
        status, recent = self.request(f"/api/browser/conversations/{parent}/open?view=recent")
        self.assertEqual(status, 200, recent)
        work = recent["work_thread"]
        self.assertIs(work["checkpoints_deferred"], True)
        self.assertEqual(work["checkpoint_count"], 3)
        self.assertNotIn("checkpoints", work)
        self.assertEqual(work["checkpoint"]["summary"], "Third checkpoint.")
        for card in recent["agent_tree"]["data"]:
            self.assertFalse({"checkpoints", "checkpoint_count", "checkpoints_deferred"} & set(card), card.keys())

        status, history = self.request(f"/api/browser/conversations/{parent}/checkpoints")
        self.assertEqual(status, 200, history)
        self.assertEqual(history["count"], 3)
        self.assertEqual([entry["summary"] for entry in history["data"]],
                         ["Third checkpoint.", "Second checkpoint.", "First checkpoint."])

        # The complete view and the detail route of older clients keep the inline history.
        status, complete = self.request(f"/api/browser/conversations/{parent}/open?view=complete")
        self.assertEqual(status, 200)
        self.assertEqual(complete["work_thread"]["checkpoints"], history["data"])
        self.assertNotIn("checkpoints_deferred", complete["work_thread"])
        status, detail = self.request(f"/api/browser/threads/{parent}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["checkpoints"], history["data"])

        # A conversation outside this workspace is not readable through the route.
        self.store.register(session_id="elsewhere", client="codex", cwd="/elsewhere", name="Elsewhere")
        status, _ = self.request("/api/browser/conversations/elsewhere/checkpoints")
        self.assertGreaterEqual(status, 400)


class SmallTimelineAbridgmentTests(ConversationOpenRevalidationFixture):
    def test_settled_bodies_older_than_the_tail_are_abridged_even_in_small_timelines(self) -> None:
        self.store.register(session_id="reader", client="codex", cwd=str(self.root), name="Reader")
        self.store.register(session_id="writer", client="claude", cwd=str(self.root), name="Writer")
        now = self.store.clock()
        sent = []
        for index in range(12):
            message = self.store.send_message(sender_session_id="writer", recipient_session_id="reader",
                                              body=f"Report {index}: " + ("r" * 1500), reply_required=False)
            sent.append(message["id"])
            with self.store._connection() as db:
                db.execute("UPDATE messages SET created_at = ?, delivered_at = ? WHERE id = ?",
                           (now - 1200 + index, now - 1200 + index, message["id"]))
        status, opened = self.request("/api/browser/conversations/reader/open?view=recent")
        self.assertEqual(status, 200, opened)
        messages = opened["coordinationMessages"]
        self.assertEqual(len(messages), 12)
        self.assertEqual(opened.get("earlierCoordinationMessages"), 0)
        self.assertIs(opened.get("coordinationMessagesWindowed"), True)
        abridged = [m for m in messages if m.get("body_abridged")]
        self.assertEqual([m["id"] for m in abridged], sent[:4])
        self.assertTrue(all(len(m["body"]) == 512 and m["body_length"] == len("Report 0: ") + 1500 for m in abridged))
        self.assertTrue(all(len(m["body"]) > 512 for m in messages[4:]))
        status, complete = self.request("/api/browser/threads/reader/messages")
        self.assertEqual(status, 200)
        self.assertFalse(any(m.get("body_abridged") for m in complete["data"]))


class StampRevalidationTests(ConversationOpenRevalidationFixture):
    def test_settled_open_revalidates_without_a_build_and_every_section_invalidates(self) -> None:
        parent, child = self.settled_conversation()
        validator = self.sessions.open_validator
        status, tag, body = self.open(parent)
        self.assertEqual(status, 200)
        self.assertTrue(tag and body)

        def revalidates_without_a_build(description):
            # The pairing is recorded only by a build during which no write
            # scope was admitted. The fixture's background workers (persistence,
            # inbox wake) write at their own pace, so a quiet build may take a
            # few requests; every request meanwhile still answers 304 by hash.
            # A 200 carries a different body: a clock-dependent predicate (an
            # execution heartbeat or a presence window) elapsed on a slow host,
            # which is a real change, so the new tag is adopted and the settled
            # content must still pair within the remaining requests.
            nonlocal tag
            for _ in range(6):
                patcher, builds = self.counting_builds()
                with patcher:
                    status, new_tag, body = self.open(parent, tag=tag)
                if status == 200:
                    self.assertNotEqual(new_tag, tag, f"{description}: a rebuilt unchanged body must revalidate by hash")
                    self.assertTrue(body, description)
                    tag = new_tag
                    continue
                self.assertEqual((status, new_tag), (304, tag), description)
                if not builds:
                    return
            self.fail(f"{description}: the settled conversation kept building on every request")

        revalidates_without_a_build("initial open")
        self.assertGreaterEqual(validator.short_circuits, 1)

        def expect_change(description, mutate, *, requires_new_tag=True):
            nonlocal tag
            mutate()
            patcher, builds = self.counting_builds()
            with patcher:
                status, new_tag, body = self.open(parent, tag=tag)
            self.assertEqual(builds, [parent], f"{description}: the changed conversation is built again")
            if requires_new_tag:
                self.assertEqual(status, 200, description)
                self.assertNotEqual(new_tag, tag, description)
                self.assertTrue(body, description)
                tag = new_tag
            elif status == 200:
                tag = new_tag
            # Once rebuilt, the new content revalidates without a build again.
            revalidates_without_a_build(description)

        expect_change("title", lambda: self.store.threads.update(parent, title="Renamed coordinator"))
        expect_change("pinned", lambda: self.store.threads.update(parent, pinned=True))
        expect_change("checkpoint", lambda: self.store.threads.checkpoint(
            parent, {"phase": "finished", "summary": "Delivered."}))
        expect_change("link", lambda: self.store.threads.add_link(
            parent, {"kind": "document", "label": "Report", "target": "https://example.test/report"}))
        expect_change("message sent", lambda: self.store.send_message(
            sender_session_id=child, recipient_session_id=parent, body="Second report."))
        def delivered():
            with self.store._connection() as db:
                db.execute("UPDATE messages SET delivered_at = ? WHERE recipient_session_id = ? AND delivered_at IS NULL",
                           (self.store.clock(), parent))
        expect_change("message delivered", delivered)
        def acknowledged():
            with self.store._connection() as db:
                db.execute("UPDATE messages SET acknowledged_at = ? WHERE recipient_session_id = ? AND acknowledged_at IS NULL",
                           (self.store.clock(), parent))
        expect_change("message acknowledged", acknowledged)
        expect_change("schedule", lambda: self.sessions.schedules.create({
            "id": str(uuid.uuid4()), "message": "Morning review", "run_at": self.store.clock() + 1800,
            "timezone": "UTC", "target_thread_id": parent}))
        # A worker's registered name is not part of the recent view; the stamp is
        # conservative, so the open is rebuilt and its unchanged body revalidates.
        expect_change("session name", lambda: self.store.register(
            session_id=child, client="codex", cwd=str(self.root), name="Renamed worker"), requires_new_tag=False)
        expect_change("child checkpoint", lambda: self.store.threads.checkpoint(
            child, {"phase": "implementation", "summary": "Worker progress."}))

        def new_family_member():
            worker = AppControlWorker(self.sessions)
            self.addCleanup(worker.close)
            worker.control.request("create", parent, {"cwd": str(self.root), "prompt": "Another worker.",
                                                       "mode": "orchestration"})
            worker.process_once()
        expect_change("family member", new_family_member)
        expect_change("dispatcher setting", lambda: self.sessions.dispatch.configure(parent, {"enabled": True}))
        expect_change("conversation model", lambda: self.sessions.update(parent, {"model": "available-model"}))
        expect_change("models cache", lambda: self.sessions.model_catalogs.__setitem__(
            "codex", [{"id": "available-model", "name": "Available"}]))

        def saved_turn():
            self.sessions._remember_thread({"id": parent, "turns": saved_turns(7), "status": {"type": "idle"}})
            self.assertTrue(self.sessions.persistence.flush(timeout=3, key=parent))
        expect_change("saved turn", saved_turn)

        def execution_snapshot():
            with self.store._connection() as db:
                db.execute("""INSERT INTO execution_runtimes (runtime_id, pid, heartbeat_at, closed_at)
                              VALUES ('runtime-test', 1, ?, NULL)""", (self.store.clock(),))
                db.execute("""INSERT OR REPLACE INTO execution_snapshots (thread_id, runtime_id, turn_id, state, source,
                              observed_at, pending_json, permissions_json) VALUES (?, 'runtime-test', 'turn-6', 'waiting_permission',
                              'test', ?, '[{"kind": "permission"}]', '{}')""", (parent, self.store.clock()))
        expect_change("execution snapshot", execution_snapshot)

        def native_subagent():
            with self.store._connection() as db:
                db.execute("""INSERT INTO native_subagents (thread_id, parent_thread_id, provider, native_id, name, role, task,
                              transcript_path, state, exited, created_at, updated_at, observed_at)
                              VALUES (?, ?, 'claude', 'native-1', 'Explorer', 'explore', 'Search', NULL, 'completed', 1,
                              ?, ?, ?)""", ("native:" + str(uuid.uuid4()), parent, self.store.clock(), self.store.clock(),
                                            self.store.clock()))
            self.sessions.family_cache.invalidate()
        expect_change("native subagent", native_subagent, requires_new_tag=False)

        # Presence is decided by the clock: a stale heartbeat changes the family's display.
        stale_clock = self.store.clock() + self.store.stale_after_seconds + 5
        with patch.object(self.store, "clock", return_value=stale_clock):
            patcher, builds = self.counting_builds()
            with patcher:
                status, new_tag, _ = self.open(parent, tag=tag)
            self.assertEqual(builds, [parent], "elapsed presence is built again")
            if status == 200:
                tag = new_tag
            revalidates_without_a_build("presence restored")

        # An open ask makes the conversation ineligible: every request builds until it is answered.
        ask = self.store.asks.create(parent, "Ship now?", blocking=True, kind="approval")
        patcher, builds = self.counting_builds()
        with patcher:
            status, new_tag, _ = self.open(parent, tag=tag)
            self.assertEqual(status, 200)
            tag = new_tag
            self.assertEqual(self.open(parent, tag=tag)[:2], (304, tag))
        self.assertEqual(builds, [parent, parent], "an ineligible conversation is built for each request")
        self.store.asks.withdraw(ask["id"], parent)
        status, tag, _ = self.open(parent, tag=tag)
        self.assertEqual(status, 200)
        revalidates_without_a_build("ask withdrawn")

    def test_a_change_that_reverts_during_the_build_is_never_paired_with_the_stale_body(self) -> None:
        parent, _ = self.settled_conversation()
        status, tag, _ = self.open(parent)
        self.assertEqual(status, 200)
        validator = self.sessions.open_validator
        validator.forget()
        original = self.sessions.open_conversation

        def write(pinned):
            # Another thread writes while this request's thread reads.
            import threading
            writer = threading.Thread(target=lambda: self.store.threads.update(parent, pinned=pinned))
            writer.start()
            writer.join(5)

        def toggling(*args, **kwargs):
            # Pinned goes on and off again while the body is being built.
            write(True)
            result = original(*args, **kwargs)
            write(False)
            return result

        with patch.object(self.sessions, "open_conversation", toggling):
            status, built_tag, _ = self.open(parent)
        self.assertEqual(status, 200)
        self.assertNotEqual(built_tag, tag, "the pinned body differs from the unpinned one")
        self.assertIsNone(next((entry for key, entry in validator.memo.items() if key[0] == parent), None),
                          "a body built across a reverted change is not recorded")
        patcher, builds = self.counting_builds()
        with patcher:
            status, current_tag, _ = self.open(parent, tag=built_tag)
        self.assertEqual(builds, [parent])
        self.assertEqual(status, 200)
        self.assertEqual(current_tag, tag, "the current body is the unpinned one")

    def test_a_live_turn_and_a_paged_view_always_build(self) -> None:
        parent, _ = self.settled_conversation()
        status, tag, _ = self.open(parent)
        self.assertEqual(status, 200)
        with self.sessions.lock:
            self.sessions.active[parent] = "turn-live"
        try:
            patcher, builds = self.counting_builds()
            with patcher:
                status, live_tag, _ = self.open(parent, tag=tag)
                self.assertEqual(status, 200)
                self.open(parent, tag=live_tag)
            self.assertEqual(builds, [parent, parent], "a conversation with a live turn builds every request")
        finally:
            with self.sessions.lock:
                self.sessions.active.pop(parent, None)
        status, complete_tag, _ = self.open(parent, query="?view=complete")
        self.assertEqual(status, 200)
        patcher, builds = self.counting_builds()
        with patcher:
            self.assertEqual(self.open(parent, tag=complete_tag, query="?view=complete")[0], 304)
            self.assertEqual(self.open(parent, tag=complete_tag, query="?before_seq=4&limit=2")[0], 200)
        self.assertEqual(builds, [parent, parent], "complete and paged views compare built bodies")

    def test_stamp_reads_every_table_the_build_reads(self) -> None:
        parent, _ = self.settled_conversation()
        self.sessions.schedules.create({"id": str(uuid.uuid4()), "message": "Review", "run_at": self.store.clock() + 1800,
                                        "timezone": "UTC", "target_thread_id": parent})
        self.sessions.dispatch.configure(parent, {"enabled": True})
        with self.store.reading(), self.store._connection() as db:
            known = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        statements: list[str] = []
        original_connect = self.store._connect
        caller_thread = threading.get_ident()

        def traced_connect():
            connection = original_connect()
            connection.set_trace_callback(
                lambda sql: statements.append(" ".join(sql.split()))
                if threading.get_ident() == caller_thread else None
            )
            return connection

        def tables_of(block):
            return {name for statement in block for name in TABLE_PATTERN.findall(statement) if name in known}

        self.store.close_idle_connections()
        # Quiesce background writer daemons so open_validator.stamp() never hits an unrelated active write scope.
        for worker in (
            self.server.thread_control,
            self.server.app_control,
            self.sessions.schedules,
            self.sessions.reviews,
            self.sessions.sidecars,
            self.sessions.event_subscriptions,
        ):
            worker.close()
        self.assertTrue(self.sessions.persistence.flush(timeout=3))
        # Warm the family snapshot and the resident history so the trace holds the warm build only.
        self.request(f"/api/browser/conversations/{parent}/open?view=recent")
        original_open = self.sessions.open_conversation

        def open_with_concurrent_snooze_wake(*args, **kwargs):
            result = original_open(*args, **kwargs)
            worker_tick = threading.Thread(target=self.store.threads.wake_snoozes, daemon=True)
            worker_tick.start()
            worker_tick.join(timeout=2)
            self.assertFalse(worker_tick.is_alive())
            return result

        with patch.object(self.store, "_connect", traced_connect):
            self.store.close_idle_connections()
            statements.clear()
            with patch.object(self.sessions, "open_conversation", open_with_concurrent_snooze_wake):
                with self.store.reading():
                    self.sessions.open_conversation(parent, recent=True)
            build_statements = list(statements)
            statements.clear()
            with self.store.reading():
                self.assertIsNotNone(self.sessions.open_validator.stamp(parent))
            stamp_statements = list(statements)
            statements.clear()
            self.sessions.family_cache.invalidate()
            self.sessions.family_snapshot()
            family_statements = list(statements)
        self.store.close_idle_connections()
        covered = tables_of(stamp_statements) | tables_of(family_statements) | {"sqlite_master", "sqlite_sequence"}
        missing = tables_of(build_statements) - covered
        self.assertEqual(missing, set(), f"the stamp does not read: {sorted(missing)}")

    def test_active_family_member_quiet_seconds_tick_preserves_settled_parent_short_circuit(self) -> None:
        parent, child = self.settled_conversation()
        for worker in (
            self.server.thread_control,
            self.server.app_control,
            self.sessions.schedules,
            self.sessions.reviews,
            self.sessions.sidecars,
            self.sessions.event_subscriptions,
        ):
            worker.close()
        self.assertTrue(self.sessions.persistence.flush(timeout=3))
        pinned_store_clock = self.store.clock()
        clock_now = [1000.0]
        with patch.object(self.store, "clock", return_value=pinned_store_clock), patch.object(
            self.sessions.watchdog, "clock", side_effect=lambda: clock_now[0]
        ):
            started = self.sessions.send(child, {"message": "Execute long child task."}, start_only=True)
            child_turn_id = started["turn"]["id"]
            self.assertIn(child, self.sessions.active)
            self.assertEqual(self.sessions.watchdog.snapshot(child)["quiet_seconds"], 0)
            self.assertTrue(self.sessions.persistence.flush(timeout=3))

            _, schedules_catalog = self.request("/api/browser/schedules")
            schedules_rev = schedules_catalog["revision"]
            status, tag, body = self.open(
                parent,
                headers={"X-Agent-Coord-Schedules-Revision": "defer"},
            )
            self.assertEqual(status, 200)
            self.assertTrue(tag and body)

            # Pair the concrete schedules_rev variant once at t = 1000.0.
            st, new_tag, _ = self.open(
                parent,
                tag=tag,
                headers={"X-Agent-Coord-Schedules-Revision": schedules_rev},
            )
            self.assertEqual((st, new_tag), (304, tag))

            # Advance monotonic watchdog time across integer seconds with no new child output or state transition.
            clock_now[0] = 1007.4
            self.assertEqual(self.sessions.watchdog.snapshot(child)["quiet_seconds"], 7)
            short_circuits_before = self.sessions.open_validator.short_circuits
            patcher, builds = self.counting_builds()
            with patcher:
                st, new_tag, _ = self.open(
                    parent,
                    tag=tag,
                    headers={"X-Agent-Coord-Schedules-Revision": schedules_rev},
                )
            self.assertEqual((st, new_tag), (304, tag), "child quiet_seconds tick must not invalidate parent 304")
            self.assertEqual(builds, [], "child quiet_seconds tick must short-circuit without rebuilding parent")
            self.assertEqual(self.sessions.open_validator.short_circuits, short_circuits_before + 1)

            # Meaningful child turn_health transitions (such as tool activity) must still invalidate and rebuild.
            self.sessions.watchdog.observe(
                "item/started",
                {
                    "threadId": child,
                    "turnId": child_turn_id,
                    "item": {"id": "cmd-1", "type": "commandExecution", "status": "inProgress"},
                },
            )
            patcher, builds = self.counting_builds()
            with patcher:
                st, updated_tag, updated_body = self.open(
                    parent,
                    tag=tag,
                    headers={"X-Agent-Coord-Schedules-Revision": schedules_rev},
                )
            self.assertEqual(builds, [parent])
            self.assertEqual(st, 200)
            self.assertNotEqual(updated_tag, tag)
            child_card = next(item for item in json.loads(updated_body)["agent_tree"]["data"] if item["thread_id"] == child)
            self.assertIs(child_card["turn_health"]["tool_active"], True)


    def test_family_snapshot_reads_no_stamp_until_a_write_scope_is_admitted(self) -> None:
        parent, _ = self.settled_conversation()
        statements: list[str] = []
        original_connect = self.store._connect
        caller_thread = threading.get_ident()

        def traced_connect():
            connection = original_connect()
            connection.set_trace_callback(
                lambda sql: statements.append(" ".join(sql.split()))
                if threading.get_ident() == caller_thread else None
            )
            return connection

        self.store.close_idle_connections()
        with patch.object(self.store, "_connect", traced_connect):
            self.store.close_idle_connections()
            first = self.sessions.family_snapshot()
            stamp_reads = self.sessions.family_cache.stamp_reads
            statements.clear()
            for _ in range(3):
                self.assertIs(self.sessions.family_snapshot(), first)
            self.assertEqual(statements, [], "a quiescent writer must not re-read the family stamp")
            self.assertEqual(self.sessions.family_cache.stamp_reads, stamp_reads)
            # A write the family stamp does not cover re-reads the stamp and keeps the snapshot.
            with self.store._connection() as db:
                db.execute("UPDATE sessions SET last_seen_at = ? WHERE session_id = ?", (self.store.clock(), parent))
            statements.clear()
            self.assertIs(self.sessions.family_snapshot(), first)
            self.assertEqual(self.sessions.family_cache.stamp_reads, stamp_reads + 1)
            self.assertTrue(any("work_threads" in statement for statement in statements), statements)
        self.store.close_idle_connections()


class RemoteRevalidationTests(ConversationOpenRevalidationFixture):
    def test_remote_gzip_revalidation_short_circuits_and_ends_with_the_pairing(self) -> None:
        import http.client
        from test_remote_access import FakeTailscale
        from agent_coord.remote_access import RemoteAccess
        self.stop_server()
        self.sessions = self.sessions.__class__(self.store, str(self.root), rpc_factory=type(self.sessions.rpc))
        remote = RemoteAccess(self.store.database_path, tailscale=FakeTailscale())
        from agent_coord.ui import make_ui_server
        import threading
        self.server = make_ui_server(self.store, port=0, cwd=str(self.root), browser_sessions=self.sessions,
                                     remote_access=remote)
        self.worker = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.worker.start()
        self.host, self.port = self.server.server_address[:2]
        self.url = f"http://127.0.0.1:{self.port}"
        remote.enable()
        authority = "mac.test.ts.net"

        def remote_request(path, headers):
            connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                connection.request("GET", path, None, {"Host": authority, **headers})
                response = connection.getresponse()
                return response.status, dict(response.getheaders()), response.read()
            finally:
                connection.close()

        link = remote.pairing()["url"]
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("POST", "/api/remote/pair", json.dumps({"token": link.split("#pair=")[1], "name": "iPhone"}),
                               {"Host": authority, "Origin": "https://" + authority, "Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            cookie = response.getheader("Set-Cookie").split(";")[0]
            response.read()
        finally:
            connection.close()

        parent, _ = self.settled_conversation(turns=40)
        path = f"/api/browser/conversations/{parent}/open?view=recent"
        status, headers, body = remote_request(path, {"Cookie": cookie, "Accept-Encoding": "gzip"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Encoding"), "gzip")
        tag = headers["ETag"]
        self.assertTrue(tag.endswith('-gzip"'))
        decoded = json.loads(gzip.decompress(body))
        self.assertEqual(decoded["work_thread"]["thread_id"], parent)
        # The pairing is recorded only by a build during which no write scope was
        # admitted, so a quiet build may take a few requests. Every request
        # meanwhile still answers 304 by hash, and the revalidation then needs none.
        for _ in range(6):
            patcher, builds = self.counting_builds()
            with patcher:
                status, headers, body = remote_request(
                    path, {"Cookie": cookie, "Accept-Encoding": "gzip", "If-None-Match": tag})
            self.assertEqual((status, headers.get("ETag"), body), (304, tag, b""))
            if not builds:
                break
        else:
            self.fail("the remote device kept building on every revalidation")
        # The identity coding has its own validator; the gzip tag does not match it.
        with patcher:
            status, headers, _ = remote_request(path, {"Cookie": cookie, "If-None-Match": tag})
        self.assertEqual(status, 200)
        self.assertFalse(headers["ETag"].endswith('-gzip"'))
        remote.revoke(remote.status()["devices"][0]["id"])
        status, _, _ = remote_request(path, {"Cookie": cookie, "Accept-Encoding": "gzip", "If-None-Match": tag})
        self.assertIn(status, (401, 403), "a revoked pairing no longer revalidates")


if __name__ == "__main__":
    unittest.main()
