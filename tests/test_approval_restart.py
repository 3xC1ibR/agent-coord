"""Run with PYTHONPATH=tests python3 -m unittest test_approval_restart."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import test_coordinator_projection as projection_tests
import test_desktop_runtime as desktop
from agent_coord import desktop_runtime as runtime
from agent_coord.provider_transport import Owner, ProviderCommandRejected, TransportError
from agent_coord.store import CoordinationError


class ApprovalRestartTests(unittest.TestCase):
    def test_written_decline_survives_coordinator_crash(self):
        fixture = desktop.RuntimeTests()
        fixture.setUp()
        self.addCleanup(fixture.temporary.cleanup)

        # Use only the isolated runtime's authenticated controls. In particular,
        # never signal a pid or process group from discovery or a process list.
        def stop_fixture():
            directory = runtime.runtime_directory(fixture.database)

            def stopped():
                if runtime.owner_available(directory):
                    return True
                try:
                    record = runtime.discover(fixture.database, timeout=.5)
                    if record:
                        runtime.control(record, "stop")
                except (OSError, RuntimeError):
                    pass
                return False

            if directory.exists():
                fixture.wait(stopped, timeout=25)
                runtime.stop_retained_transport(fixture.database)

        self.addCleanup(stop_fixture)
        fixture.env = {
            "HOME": str(fixture.root), "PATH": f"{fixture.root}/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "RIBBON_FAKE_ROOT": str(fixture.root), "PYTHONPATH": str(fixture.resources / "backend"),
            "PYTHONDONTWRITEBYTECODE": "1", "NO_PROXY": "*",
        }
        # The test provider reads every frame but emits no subsequent event
        # until released. Keep the production transport and supervisor intact.
        provider = fixture.root / "bin/codex"
        source = provider.read_text()
        self.assertEqual(source.count("        approval.wait()"), 1)
        provider.write_text(source.replace(
            "        approval.wait()", "        approval.wait()\n"
            "        while not (root / 'release').exists(): time.sleep(.01)"
        ))
        # Only the temporary coordinator can exit itself. Its replacement
        # observes a different marker, even with the same surviving transport.
        entry = fixture.resources / "backend.py"
        entry.write_text(entry.read_text().replace("def main() -> int:", """
def main() -> int:
    if "--runtime-serve" in sys.argv:
        def crash():
            import time
            marker = Path(os.environ["RIBBON_FAKE_ROOT"]) / f"exit-{os.getpid()}"
            while not marker.exists():
                time.sleep(.01)
            os._exit(97)
        threading.Thread(target=crash, daemon=True).start()
"""))
        url = fixture.launch()["url"]
        thread = fixture.api(url, "api/browser/sessions", {"cwd": str(fixture.root)})["session"]["thread_id"]
        path = "api/browser/sessions/" + thread
        fixture.api(url, path + "/messages", {"message": "one"})
        request, = fixture.wait(lambda: fixture.api(url, path)["requests"])
        route = path + "/requests/" + request["key"]
        provider_pid = (fixture.root / "provider.pid").read_text()
        before = runtime.control(runtime.discover(fixture.database), "status")

        def responses():
            return [call for call in fixture.calls() if call.get("id") == 900 and "result" in call]

        def writes():
            with closing(sqlite3.connect(fixture.database)) as db:
                return {row[0] for row in db.execute(
                    "SELECT command_id FROM coordinator_commands WHERE operation='write' AND outcome='written'"
                )}

        previous = writes()
        body = {"decision": "decline"}
        fixture.api(url, route, body)
        fixture.wait(responses)
        self.assertEqual(responses(), [{"id": 900, "result": body}])
        self.assertEqual(len(writes() - previous), 1)
        self.assertEqual(fixture.api(url, path)["requests"], [])
        original_token = fixture.api(url, "api/browser/config")["token"]
        original_upstream_token = fixture.api(before["upstream_url"], "api/browser/config")["token"]
        (fixture.root / f"exit-{before['pid']}").touch()

        def recovered():
            try:
                record = runtime.discover(fixture.database, timeout=.5)
                status = runtime.control(record, "status", timeout=1) if record else None
                return status if status and status["pid"] != before["pid"] else None
            except (OSError, RuntimeError):
                return None

        after = fixture.wait(recovered)
        self.assertEqual(provider_pid, (fixture.root / "provider.pid").read_text())
        self.assertEqual(after["transport"]["instance"], before["transport"]["instance"])
        detail = fixture.api(url, path)
        self.assertEqual(detail["activeTurn"], request["params"]["turnId"])
        restored = [item["key"] for item in detail["requests"]]
        if restored:
            self.assertEqual(restored, [request["key"]])
        self.assertEqual(len(responses()), 1)
        self.assertEqual(len(writes() - previous), 1)
        # The edge keeps its token. The new coordinator issues a fresh one.
        self.assertTrue(fixture.api(after["upstream_url"], "api/browser/config")["token"] != original_upstream_token)
        retry = Request(url + route, data=json.dumps(body).encode(),
                        headers={"Content-Type": "application/json", "X-Agent-Coord-Token": original_token})
        try:
            with urlopen(retry, timeout=5) as response:
                retained_status = response.status
        except HTTPError as error:
            retained_status = error.code
            error.close()

        refreshed_status = None
        if retained_status != 200:
            try:
                fixture.api(after["upstream_url"], route, body)
            except HTTPError as error:
                refreshed_status = error.code
            else:
                refreshed_status = 200
        (fixture.root / "release").touch()
        fixture.wait(lambda: not fixture.api(url, path)["running"])
        self.assertEqual(sum(call.get("method") == "turn/start" for call in fixture.calls()), 1)
        self.assertEqual((restored, retained_status, refreshed_status, len(writes() - previous), responses()),
                         ([], 400, 400, 1, [{"id": 900, "result": body}]))

    def test_successful_status_checkpoint_overlapping_settlement(self):
        # Compare the same schedule with the failed-event test in ProjectionTests.
        fixture = projection_tests.ProjectionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.attach_codex_rpc()
        projection, sessions = fixture.projection, fixture.sessions
        projection.project(fixture.approval_event(1, 17))
        key, = sessions.requests
        event = fixture.event(2, "thread/status/changed", status={"type": "active"})
        written, projecting, settling = threading.Event(), threading.Event(), threading.Event()
        lock, call, frame = projection.projection_lock, fixture.client.call, projection._bounded_frame

        def pause_after_receipt(action, **values):
            receipt = call(action, **values)
            if action == "command":
                written.set()
                self.assertTrue(projecting.wait(3))
            return receipt

        class ObservedLock:
            def __enter__(self):
                if not lock.acquire(blocking=False):
                    settling.set()
                    if not lock.acquire(timeout=3):
                        raise AssertionError("Projection lock did not become available")

            def __exit__(self, *args):
                lock.release()

        def project_during_answer(*args):
            # Hold the event just after its rollback snapshot until the answer
            # either finishes or blocks on the projection lock.
            projecting.set()
            self.assertTrue(settling.wait(3))
            return frame(*args)

        with (patch.object(fixture.client, "call", pause_after_receipt),
              patch.object(projection, "projection_lock", ObservedLock()),
              patch.object(projection, "_bounded_frame", project_during_answer),
              ThreadPoolExecutor(max_workers=1) as pool):
            answer = pool.submit(sessions.answer, fixture.identity, key, {"decision": "decline"})
            answer.add_done_callback(lambda _: settling.set())
            self.assertTrue(written.wait(3))
            projection.project(event)
            self.assertEqual(answer.result(timeout=3), {})

        self.assertTrue(sessions.persistence.flush())
        self.assertEqual(projection.cursor, 2)
        self.assertFalse(sessions.requests)
        projection.load()
        self.assertNotIn(key, sessions.requests)


class AnswerReceiptTests(unittest.TestCase):
    """Keep the SQLite transport journal and fences, replacing only pipe I/O."""

    def setUp(self):
        self.fixture = projection_tests.ProjectionTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.fixture.attach_codex_rpc()
        self.sessions, self.projection = self.fixture.sessions, self.fixture.projection
        self.thread_id = self.fixture.identity
        self.owner = Owner(self.fixture.temporary.name)
        self.addCleanup(self.owner.journal.close)
        self.client = self.fixture.client
        self.client.record = {"instance": self.owner.instance}
        self.client.epoch = 0
        self.client.call = self.dispatch
        self.claim()
        # Never start a process, even on unexpected transport commands.
        patcher = patch.object(self.owner, "_command", return_value={"bytes": 40})
        self.write = patcher.start()  # TestCase.enterContext requires Python 3.11.
        self.addCleanup(patcher.stop)

    def claim(self):
        self.claimed = self.owner.dispatch({"action": "claim", "expected_epoch": self.client.epoch,
                                           "coordinator": f"coordinator-{self.client.epoch}"})
        self.client.epoch = self.claimed["epoch"]

    def dispatch(self, action, **values):
        if action == "acknowledge_events":
            return {}  # Input events are injected directly into the projection.
        return self.owner.dispatch({"action": action, **self.claimed, **values})

    def approval(self, sequence=1, native_id=17):
        previous = set(self.sessions.requests)
        self.projection.project(self.fixture.approval_event(sequence, native_id))
        key, = self.sessions.requests.keys() - previous
        return key

    def decline(self, key):
        return self.sessions.answer(self.thread_id, key, {"decision": "decline"})

    def commands(self):
        store = self.fixture.store
        with store.reading(), store._connection() as db:
            return [dict(row) for row in db.execute("SELECT * FROM coordinator_commands ORDER BY rowid")]

    def test_absent_intent_needs_a_new_fence_and_explicit_decision(self):
        key = self.approval()
        with patch.object(self.client, "call", side_effect=TransportError("lost before admission")):
            with self.assertRaises(TransportError):
                self.decline(key)
        self.projection.recover_commands()
        self.assertIsNotNone(self.projection.delivery_error)
        with self.assertRaises(CoordinationError):
            self.decline(key)
        self.claim()
        self.projection.load()
        self.projection.recover_commands()
        self.assertEqual(set(self.sessions.requests), {key})
        self.assertEqual(self.commands()[0]["outcome"], "rejected")
        self.write.assert_not_called()
        self.decline(key)
        self.write.assert_called_once()
        self.assertFalse(self.sessions.requests)

    def test_lost_receipt_is_protected_until_the_settled_checkpoint(self):
        key = self.approval()
        since = self.sessions.execution.turn_waits[self.thread_id]["waiting_since"]
        with (patch.object(self.fixture.store, "clock", return_value=since + 12),
              patch.object(self.projection, "_record_outcome", side_effect=RuntimeError("crash")),
              self.assertRaisesRegex(RuntimeError, "crash")):
            self.decline(key)
        command, = self.commands()
        self.assertEqual(command["outcome"], "pending")
        self.assertNotIn("decline", json.dumps(command))
        self.assertNotIn("data", json.loads(command["value_json"]))
        self.projection.maintain_receipts(force=True, retain_count=0)
        self.assertEqual(self.owner.journal.receipt_count, 1)
        self.claim()
        with patch.object(self.fixture.store, "clock", return_value=since + 600):
            self.projection.load()
        self.assertFalse(self.sessions.pending_requests(self.thread_id))
        wait = self.sessions.execution.turn_waits[self.thread_id]
        self.assertEqual((wait["waiting_since"], wait["wait_seconds"]), (None, 12))
        self.assertEqual(self.commands()[0]["outcome"], "written")
        self.projection.maintain_receipts(force=True, retain_count=0)
        self.assertEqual((self.owner.journal.receipt_count, self.commands()), (0, []))
        self.projection.load()
        self.assertEqual(self.sessions.execution.turn_waits[self.thread_id], wait)
        with self.assertRaisesRegex(CoordinationError, "no longer pending"):
            self.decline(key)
        self.write.assert_called_once()

    def test_refusal_allows_retry_but_uncertainty_blocks_both_decisions(self):
        key = self.approval()
        self.write.side_effect = [ProviderCommandRejected("no bytes"), TransportError("partial frame")]
        with self.assertRaises(ProviderCommandRejected):
            self.decline(key)
        self.claim()
        self.projection.load()
        with self.assertRaises(TransportError):
            self.decline(key)
        self.projection.maintain_receipts(force=True, retain_count=0)
        self.claim()
        self.projection.load()
        self.assertEqual([row["outcome"] for row in self.commands()], ["uncertain"])
        self.assertEqual(set(self.sessions.requests), {key})
        self.assertIn("uncertain", self.projection.delivery_error)
        for decision in ("accept", "decline"):
            with self.assertRaises(CoordinationError):
                self.sessions.answer(self.thread_id, key, {"decision": decision})
        self.assertEqual(self.write.call_count, 2)

    def test_sqlite_failure_after_write_leaves_recoverable_intent(self):
        key = self.approval()
        with self.fixture.store._connection() as db:
            db.execute("""CREATE TRIGGER refuse_receipt BEFORE UPDATE ON coordinator_commands
                          WHEN NEW.outcome = 'written' BEGIN SELECT RAISE(ABORT, 'refused receipt'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "refused receipt"):
            self.decline(key)
        self.assertEqual(self.commands()[0]["outcome"], "pending")
        with self.fixture.store._connection() as db:
            db.execute("DROP TRIGGER refuse_receipt")
        self.claim()
        self.projection.load()
        self.assertFalse(self.sessions.requests)
        self.assertEqual(self.commands()[0]["outcome"], "written")
        self.write.assert_called_once()

    def test_late_receipt_preserves_other_pending_request_and_reused_native_id(self):
        first = self.approval()
        since = self.sessions.execution.turn_waits[self.thread_id]["waiting_since"]
        other = self.approval(2, 18)
        with patch.object(self.projection, "_record_outcome", side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.decline(first)
        self.projection.project(self.fixture.event(3, "serverRequest/resolved", requestId=17))
        replacement = self.approval(4, 17)
        self.claim()
        self.projection.load()
        self.assertEqual(set(self.sessions.requests), {other, replacement})
        self.assertEqual(self.sessions.execution.turn_waits[self.thread_id]["waiting_since"], since)
        self.write.assert_called_once()
        self.decline(replacement)
        self.projection.load()
        self.assertEqual(set(self.sessions.requests), {other})
        self.assertEqual(self.sessions.execution.turn_waits[self.thread_id]["waiting_since"], since)

    def test_lost_claude_receipt_settles_adapter_and_browser_together(self):
        self.thread_id, frame = self.fixture.claude_wake_channel()
        self.projection.project(frame({"type": "message_start", "message": {"id": "message"}}))
        self.projection.project(frame(type="control_request", request_id="permission",
                                      request={"subtype": "can_use_tool", "tool_name": "Read", "input": {}}))
        self.projection.load()  # Reattach a real ClaudeConnection to the isolated journal.
        key, = self.sessions.requests
        with patch.object(self.projection, "_record_outcome", side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.decline(key)
        self.claim()
        self.projection.load()
        self.assertFalse(self.sessions.requests)
        self.assertFalse(self.sessions.claude.requests)
        self.write.assert_called_once()
        response = json.loads(self.write.call_args.args[2]["data"])["response"]
        self.assertEqual((response["request_id"], response["response"]["behavior"]), ("permission", "deny"))

    def test_turnless_claude_receipt_settles_after_a_later_turn_starts(self):
        # A Claude request outside a tracked turn has no turnId. Claude can open
        # a turn after reading the answer; recovery must still settle that request.
        self.thread_id, frame = self.fixture.claude_wake_channel()
        self.projection.project(frame(type="control_request", request_id="permission",
                                      request={"subtype": "can_use_tool", "tool_name": "Read", "input": {}}))
        self.projection.load()  # Reattach a real ClaudeConnection to the isolated journal.
        key, = self.sessions.requests
        self.assertIsNone(self.sessions.requests[key]["params"]["turnId"])
        with patch.object(self.projection, "_record_outcome", side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.decline(key)
        self.projection.project(frame({"type": "message_start", "message": {"id": "message"}}))
        self.assertIn(self.thread_id, self.sessions.active)
        self.claim()
        self.projection.load()
        self.assertFalse(self.sessions.requests)
        self.assertFalse(self.sessions.claude.requests)
        with self.assertRaises(CoordinationError):
            self.decline(key)
        self.write.assert_called_once()

    def test_lost_acknowledgement_reconciles_without_restart_or_private_payload(self):
        event = self.fixture.event(1, "item/tool/requestUserInput", questions=[{"id": "question"}])
        event["data"] = json.dumps({**json.loads(event["data"]), "id": 17})
        self.projection.project(event)
        key, = self.sessions.requests
        body = {"answers": {"question": {"answers": ["private fixture text"]}}}

        def lose_acknowledgement(action, **values):
            self.assertEqual(action, "command")
            self.dispatch(action, **values)
            raise TransportError("lost acknowledgement")

        with (patch.object(self.client, "call", lose_acknowledgement), self.assertRaises(TransportError)):
            self.sessions.answer(self.thread_id, key, body)
        self.assertNotIn("private fixture text", json.dumps(self.commands()))
        with patch.object(self.client, "call", return_value={"outcome": "writing"}):
            self.projection.recover_commands()
        self.assertIsNotNone(self.projection.delivery_error)
        with self.assertRaises(CoordinationError):
            self.sessions.answer(self.thread_id, key, body)
        self.projection.recover_commands()
        self.assertIsNone(self.projection.delivery_error)
        self.assertFalse(self.sessions.requests)
        self.assertEqual(self.sessions.events[-1]["method"], "browser/requests")
        self.projection.load()
        self.assertFalse(self.sessions.requests)
        self.write.assert_called_once()
        self.assertEqual(json.loads(self.write.call_args.args[2]["data"]), {"id": 17, "result": body})

    def test_completed_turn_wins_over_interrupted_receipt_recording(self):
        key = self.approval()
        with (patch.object(self.projection, "_record_outcome", side_effect=RuntimeError("crash")),
              self.assertRaisesRegex(RuntimeError, "crash")):
            self.decline(key)
        turn = {"id": self.fixture.turn_id, "status": "completed", "items": []}
        self.projection.project(self.fixture.event(2, "turn/completed", turn=turn))
        self.assertTrue(self.sessions.persistence.flush())
        self.claim()
        with patch.object(self.sessions.execution, "capture") as capture:
            self.projection.load()
            capture.assert_not_called()
        self.assertNotIn(self.thread_id, self.sessions.active)
        self.assertFalse(self.sessions.requests)
        self.write.assert_called_once()

    def test_replaced_turn_cannot_receive_an_old_request(self):
        key = self.approval()
        self.projection.project(self.fixture.event(2, "turn/started",
                                turn={"id": "next-turn", "status": "inProgress", "items": []}))
        with self.assertRaisesRegex(CoordinationError, "different turn"):
            self.decline(key)
        self.write.assert_not_called()
        self.assertEqual(self.commands(), [])
