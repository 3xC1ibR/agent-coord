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
        # Retry with the retained edge token and again after refreshing it.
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
                fixture.api(url, route, body)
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
