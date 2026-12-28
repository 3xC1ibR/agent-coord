from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
import urllib.error
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest.mock import MagicMock, patch

PLUGIN_SCRIPTS = Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(PLUGIN_SCRIPTS))

from agent_coord.managed_pty import output_log_path
from agent_coord.store import CoordinationError, CoordinationStore
from agent_coord.ui import LoopbackHTTPServer, _handler, build_snapshot, make_ui_server
from agent_coord.codex_app_server import BrowserSessions
from agent_coord.message_timeline import message_changes, message_cursor
from test_codex_app_server import FakeCodex


class HTTPRequestWorkerTests(unittest.TestCase):
    def test_short_requests_reuse_database_readers_while_streams_remain_open(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CoordinationStore(Path(directory) / "fixture.sqlite3")
            readers = set()
            release = threading.Event()
            entered = threading.Barrier(3)

            class Probe(BaseHTTPRequestHandler):
                def do_GET(self):
                    if self.path == "/stream":
                        entered.wait(timeout=5)
                        release.wait(timeout=5)
                    else:
                        with store.reading(), store._connection() as db:
                            db.execute("SELECT COUNT(*) FROM work_threads").fetchone()
                            readers.add(db)
                    self.send_response(200)
                    self.end_headers()

                def log_message(self, *args):
                    pass

            server = LoopbackHTTPServer(("127.0.0.1", 0), Probe)
            server.max_idle_workers = 1
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            address = "http://127.0.0.1:" + str(server.server_port)

            def request(path):
                with urllib.request.urlopen(address + path, timeout=5) as response:
                    response.read()

            streams = [threading.Thread(target=request, args=("/stream",)) for _ in range(2)]
            try:
                for stream in streams:
                    stream.start()
                entered.wait(timeout=5)
                for _ in range(12):
                    request("/short")
                self.assertLess(len(readers), 6, "fresh HTTP connections repeatedly reopened the database")
            finally:
                release.set()
                for stream in streams:
                    stream.join(5)
                server.shutdown()
                server.server_close()
                worker.join(5)


class MonitorBrowserTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is required for folder tests")
    def test_folder_selection(self):
        result = subprocess.run(["node", "--test", str(Path(__file__).with_name("test_web_folders.js"))],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node is required for mobile chat tests")
    def test_mobile_chat_behavior(self) -> None:
        result = subprocess.run(
            ["node", "--test", str(Path(__file__).with_name("test_mobile_chat.js"))],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node is required for slash command browser tests")
    def test_slash_command_autocomplete(self) -> None:
        result = subprocess.run(
            ["node", "--test", str(Path(__file__).with_name("test_web_slash_commands.js"))],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node is required for monitor browser tests")
    def test_monitor_refresh_behavior(self) -> None:
        result = subprocess.run(
            ["node", "--test", str(Path(__file__).with_name("test_monitor_ui.js"))],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class OperatorUITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.now = 1_700_000_000.0
        self.store = CoordinationStore(
            self.root / "state.sqlite3", clock=lambda: self.now
        )
        self.addCleanup(self.store.close_idle_connections)
        self.store.register(
            session_id="parent", client="codex", cwd=str(self.root), name="release"
        )
        self.store.register(
            session_id="child", client="claude", cwd=str(self.root), name="validator"
        )
        self.store.create_delegation(
            parent_session_id="parent",
            cwd=str(self.root),
            bead_id="work-a",
            scopes=["tests/**"],
            instructions="Validate the release.",
            mode="reviewed",
            client="claude",
            runtime_kind="managed-pty",
            name="release-validator",
            delegation_id="delegation-a",
        )
        child_log = output_log_path(self.store, "delegation-a")
        self.store.mark_delegation_launched(
            "delegation-a",
            runtime_kind="managed-pty",
            supervisor_pid=700,
            output_log_path=str(child_log),
        )
        self.store.set_delegation_child_process(
            "delegation-a",
            supervisor_pid=700,
            child_pid=701,
            output_log_path=str(child_log),
        )
        self.store.attach_delegation("delegation-a", "child")
        child_log.write_text("focused tests passed\n")

    def add_second_child(self) -> None:
        self.now += 10
        self.store.register(
            session_id="child-alpha",
            client="codex",
            cwd=str(self.root),
            name="alpha-worker",
        )
        self.store.create_delegation(
            parent_session_id="parent",
            cwd=str(self.root),
            bead_id="work-b",
            scopes=["src/**"],
            instructions="Implement work-b.",
            mode="reviewed",
            runtime_kind="managed-pty",
            name="alpha-worker",
            delegation_id="delegation-b",
        )
        self.store.attach_delegation("delegation-b", "child-alpha")

    def test_snapshot_contains_parent_child_status_and_output(self) -> None:
        snapshot = build_snapshot(self.store, parent_session_id="parent")

        self.assertEqual(snapshot["process_count"], 2)
        parent = snapshot["parents"][0]
        self.assertEqual(parent["session_id"], "parent")
        child = parent["children"][0]
        self.assertEqual(child["child_session_id"], "child")
        self.assertEqual(child["runtime_kind"], "managed-pty")
        self.assertEqual(child["name"], "release-validator")
        self.assertIn("focused tests passed", child["output"])
        self.assertEqual(snapshot["sort_by"], "last_activity")

    def test_snapshot_persists_zellij_output_for_later_ui_restarts(self) -> None:
        self.store.register(
            session_id="zellij-child",
            client="codex",
            cwd=str(self.root),
            name="zellij-validator",
        )
        self.store.create_delegation(
            parent_session_id="parent",
            cwd=str(self.root),
            bead_id="work-zellij",
            scopes=["README.md"],
            instructions="Validate in Zellij.",
            mode="reviewed",
            runtime_kind="zellij",
            delegation_id="delegation-zellij",
        )
        self.store.mark_delegation_launched(
            "delegation-zellij",
            runtime_kind="zellij",
            zellij_session="test-session",
            pane_id="terminal_42",
        )
        self.store.attach_delegation("delegation-zellij", "zellij-child")
        with (
            patch(
                "agent_coord.managed_pty.shutil.which",
                return_value="/mock/zellij",
            ),
            patch(
                "agent_coord.managed_pty.ZellijClient.dump_screen",
                return_value="Persisted Zellij output\n",
            ),
        ):
            first = build_snapshot(self.store, parent_session_id="parent")

        reopened = CoordinationStore(self.store.database_path)
        with patch("agent_coord.managed_pty.shutil.which", return_value=None):
            second = build_snapshot(reopened, parent_session_id="parent")

        first_child = next(
            child
            for child in first["parents"][0]["children"]
            if child["delegation_id"] == "delegation-zellij"
        )
        second_child = next(
            child
            for child in second["parents"][0]["children"]
            if child["delegation_id"] == "delegation-zellij"
        )
        self.assertEqual(first_child["output"], "Persisted Zellij output")
        self.assertEqual(second_child["output"], first_child["output"])

    def test_snapshot_explains_missing_legacy_zellij_output(self) -> None:
        self.store.create_delegation(
            parent_session_id="parent",
            cwd=str(self.root),
            bead_id="work-legacy",
            scopes=["README.md"],
            instructions="Legacy Zellij work.",
            mode="reviewed",
            runtime_kind="zellij",
            delegation_id="delegation-legacy",
        )
        self.store.mark_delegation_launched(
            "delegation-legacy",
            runtime_kind="zellij",
            zellij_session="gone-session",
            pane_id="terminal_99",
        )
        self.store.cancel_delegation(
            "delegation-legacy",
            parent_session_id="parent",
            reason="Recovered final result.",
        )

        with patch("agent_coord.managed_pty.shutil.which", return_value=None):
            snapshot = build_snapshot(self.store, parent_session_id="parent")

        child = next(
            child
            for child in snapshot["parents"][0]["children"]
            if child["delegation_id"] == "delegation-legacy"
        )
        self.assertIn("No terminal snapshot", child["output"])
        self.assertIn("Recovered final result.", child["output"])

    def test_snapshot_filters_repository_and_sorts_tree(self) -> None:
        self.add_second_child()

        created = build_snapshot(
            self.store,
            cwd=str(self.root),
            sort_by="created",
        )
        by_name = build_snapshot(
            self.store,
            cwd=str(self.root),
            sort_by="name",
        )
        self.now += 10
        self.store.touch("child")
        by_activity = build_snapshot(self.store, cwd=str(self.root))

        self.assertEqual(created["repository"], str(self.root.resolve()))
        self.assertEqual(created["parents"][0]["children"][0]["name"], "alpha-worker")
        self.assertEqual(by_name["parents"][0]["children"][0]["name"], "alpha-worker")
        self.assertEqual(
            by_activity["parents"][0]["children"][0]["name"],
            "release-validator",
        )

        other = self.root / "other"
        other.mkdir()
        self.now += 10
        self.store.register(
            session_id="other-parent",
            client="codex",
            cwd=str(other),
            name="other",
        )
        self.store.create_delegation(
            parent_session_id="other-parent",
            cwd=str(other),
            bead_id="work-other",
            scopes=["src/**"],
            instructions="Other repository work.",
            mode="reviewed",
            delegation_id="delegation-other",
        )

        self.assertEqual(len(build_snapshot(self.store)["parents"]), 2)
        filtered = build_snapshot(self.store, cwd=str(self.root))
        self.assertEqual(
            {item["session_id"] for item in filtered["parents"]}, {"parent", "other-parent"}
        )
        filtered = build_snapshot(self.store, cwd=str(other))
        self.assertEqual(
            [item["session_id"] for item in filtered["parents"]], ["other-parent"]
        )

    def test_snapshot_includes_complete_message_history_without_mutation(self) -> None:
        first = self.store.send_message(
            sender_session_id="parent",
            recipient_session_id="child",
            body="First message.",
        )
        self.store.inbox("child")
        self.store.acknowledge("child", first["id"])
        second = self.store.send_message(
            sender_session_id="parent",
            recipient_session_id="child",
            body="Second message.",
        )

        snapshot = build_snapshot(self.store, parent_session_id="parent")
        child = snapshot["parents"][0]["children"][0]

        self.assertEqual(
            [message["id"] for message in child["messages"]],
            [first["id"], second["id"]],
        )
        self.assertEqual(child["pending_delivery_count"], 1)
        pending = self.store.inbox("child", mark_delivered=False)
        self.assertEqual([message["id"] for message in pending], [second["id"]])

    def test_http_ui_serves_shell_and_snapshot(self) -> None:
        server = make_ui_server(
            self.store,
            host="127.0.0.1",
            port=0,
            parent_session_id="parent",
            cwd=str(self.root),
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address[:2]
        try:
            with urllib.request.urlopen(
                f"http://{host}:{port}/monitor", timeout=2
            ) as response:
                page = response.read().decode()
            with urllib.request.urlopen(
                f"http://{host}:{port}/api/snapshot", timeout=2
            ) as response:
                payload = json.loads(response.read())
        finally:
            server.shutdown()
            thread.join(2)
            server.server_close()

        self.assertIn("Process tree", page)
        self.assertIn('id="sort"', page)
        self.assertIn("child-card", page)
        self.assertEqual(payload["repository"], str(self.root.resolve()))
        self.assertEqual(payload["parents"][0]["children"][0]["bead_id"], "work-a")

    def test_expected_client_disconnect_does_not_escape_handler(self) -> None:
        handler_type = _handler(self.store, "parent", str(self.root))
        handler = object.__new__(handler_type)
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.wfile = MagicMock()
        handler.wfile.write.side_effect = BrokenPipeError(errno.EPIPE, "closed")
        handler.close_connection = False

        handler._send(HTTPStatus.OK, "text/plain", b"response")

        self.assertTrue(handler.close_connection)

    def test_ui_rejects_non_loopback_binding(self) -> None:
        with self.assertRaisesRegex(CoordinationError, "only binds to loopback"):
            make_ui_server(self.store, host="0.0.0.0", port=0)

    def test_snapshot_includes_standalone_sessions(self) -> None:
        self.store.register(session_id="standalone", client="codex", cwd=str(self.root))
        ids = {item["session_id"] for item in build_snapshot(self.store)["parents"]}
        self.assertEqual(ids, {"parent", "standalone"})


class BrowserHTTPTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.server = make_ui_server(self.store, port=0, cwd=str(self.root), browser_sessions=self.sessions)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop_server)
        self.url = "http://127.0.0.1:" + str(self.server.server_address[1])
        self.token = self.request("/api/browser/config")[1]["token"]

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(2)
        self.store.close_idle_connections()

    def test_minimal_read_receipt_validates_cursors_without_projecting_thread_detail(self):
        thread = self.sessions.create({})["session"]["thread_id"]
        route = "/api/browser/threads/" + thread
        markers = {"seen": True, "seen_checkpoint_id": 0, "seen_completion_id": 0}
        with patch.object(self.sessions, "work_thread", wraps=self.sessions.work_thread) as detail:
            status, result = self.request(route, markers, {"Prefer": "return=minimal"})
            self.assertEqual((status, result), (200, {"seen": True}))
            self.assertEqual(detail.call_count, 0)
            self.assertEqual(self.request(route, {**markers, "seen_completion_id": 999999},
                                          {"Prefer": "return=minimal"})[0], 400)
        self.assertEqual(self.request(route, markers)[1]["thread_id"], thread)
        self.assertEqual(self.request(route, {"title": "Revised title"},
                                      {"Prefer": "return=minimal"})[1]["title"], "Revised title")

    def test_truncated_request_body_is_a_validation_response(self):
        import socket
        from agent_coord.ui_error_alerts import classify
        thread = self.sessions.create({})["session"]["thread_id"]
        body = b'{"seen": true, "seen_checkpoint_id": 0'
        reported = []
        alerts = self.server.RequestHandlerClass.error_alerts
        with patch.object(alerts, "report", side_effect=lambda **fields: reported.append(fields) or True), \
                socket.create_connection(self.server.server_address, timeout=4) as connection:
            connection.sendall((f"POST /api/browser/threads/{thread} HTTP/1.1\r\nHost: 127.0.0.1:{self.server.server_address[1]}\r\n"
                                f"Content-Type: application/json\r\nX-Agent-Coord-Token: {self.token}\r\n"
                                f"Content-Length: {len(body) + 40}\r\nConnection: close\r\n\r\n").encode() + body)
            connection.shutdown(socket.SHUT_WR)  # The page closed before the rest of the upload.
            response = b""
            while chunk := connection.recv(65536):
                response += chunk
        head, _, payload = response.partition(b"\r\n\r\n")
        self.assertTrue(head.startswith(b"HTTP/1.0 400") or head.startswith(b"HTTP/1.1 400"), head)
        self.assertEqual(json.loads(payload), {"error": "Request body is incomplete."})
        self.assertEqual(len(reported), 1)
        self.assertEqual(classify(reported[0]["source"], reported[0]["error_class"],
                                  reported[0]["http_status"], reported[0]["message"]), "validation")

    def test_recording_a_visit_reuses_the_thread_list_and_renaming_rebuilds_it(self):
        thread = self.sessions.create({})["session"]["thread_id"]
        self.sessions.activity.configure(True)
        event = {"kind": "visit_started", "thread_id": thread, "event_id": "open",
                 "visit_id": "visit", "window_id": "window", "source": "navigation",
                 "occurred_at": self.store.clock()}
        with patch("agent_coord.codex_app_server.INVENTORY_REUSE_SECONDS", 60), patch.object(
                self.sessions, "list_work_threads", wraps=self.sessions.list_work_threads) as builds:
            before = self.request("/api/browser/threads")
            self.assertEqual(before[0], 200)
            self.assertEqual(self.request("/api/browser/activity/events", {"events": [event]})[0], 200)
            self.assertEqual(self.request("/api/browser/threads"), before)
            self.assertEqual(builds.call_count, 1)
            self.assertEqual(self.request("/api/browser/threads/" + thread, {"title": "Renamed"})[0], 200)
            after = self.request("/api/browser/threads")
            self.assertEqual(next(t for t in after[1]["data"] if t["thread_id"] == thread)["title"], "Renamed")
            self.assertEqual(builds.call_count, 2)

    def test_reopening_workspace_reuses_only_matching_static_asset_bytes(self):
        from agent_coord import ui
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            home = b'<link rel="stylesheet" href="/styles.css"><script src="/app.js" defer></script>'
            (root / "index.html").write_bytes(home)
            (root / "app.js").write_bytes(b"first revision")
            (root / "styles.css").write_bytes(b"body {}")

            def get(path):
                with urllib.request.urlopen(self.url + path, timeout=3) as response:
                    return response.read(), response.headers["Cache-Control"]

            with patch.object(ui, "_WEB_ROOT", root):
                html, policy = get("/")
                self.assertEqual(policy, "no-store")
                assets = re.findall(rb'(?:src|href)="([^"]+)"', html)
                self.assertEqual(len(assets), 2)
                for address in assets:
                    body, policy = get(address.decode())
                    self.assertIn(b"?v=" + hashlib.sha256(body).hexdigest().encode(), address)
                    self.assertIn("immutable", policy)
                    self.assertIn("private", policy)
                script = assets[1].decode()
                (root / "app.js").write_bytes(b"second revision")
                self.assertEqual(get(script), (b"second revision", "no-store"))
                self.assertNotIn(script.encode(), get("/")[0])
                self.assertEqual(get("/app.js")[1], "no-store")
                self.assertEqual(get("/api/browser/config" + script[script.index("?"):])[1], "no-store")

    def test_frontend_asset_version_matches_document_and_updates_existing_and_reconnected_streams(self):
        from agent_coord import ui
        asset_roots = []
        for revision in ("first", "second"):
            root = self.root / revision
            root.mkdir()
            (root / "index.html").write_bytes(b'<meta name="frontend-asset-version" content="">'
                                              b'<script src="/app.js"></script>')
            (root / "app.js").write_text(revision, encoding="utf-8")
            asset_roots.append(root)

        def get_version():
            status, config = self.request("/api/browser/config")
            self.assertEqual(status, 200)
            version = config["frontendAssetVersion"]
            with urllib.request.urlopen(self.url + "/", timeout=4) as response:
                self.assertIn(f'name="frontend-asset-version" content="{version}"'.encode(), response.read())
            return version

        def next_batch(stream):
            for line in iter(stream.readline, b""):
                if line.startswith(b"data: "):
                    return json.loads(line[6:])
            self.fail("The event stream closed before delivering a batch.")

        events_url = self.url + "/api/browser/events"
        with patch.object(ui, "_WEB_ROOT", asset_roots[0]):
            first = get_version()
            with urllib.request.urlopen(events_url, timeout=4) as stream:
                self.assertEqual(next_batch(stream)["frontendAssetVersion"], first)
                with patch.object(ui, "_WEB_ROOT", asset_roots[1]):
                    second = get_version()
                    self.assertNotEqual(second, first)
                    for _ in range(3):
                        batch_version = next_batch(stream).get("frontendAssetVersion")
                        if batch_version:
                            break
                    self.assertEqual(batch_version, second)
                    with urllib.request.urlopen(events_url, timeout=4) as reconnected:
                        self.assertEqual(next_batch(reconnected)["frontendAssetVersion"], second)

    def test_every_workspace_script_and_stylesheet_can_be_reused_on_a_new_document(self):
        with urllib.request.urlopen(self.url + "/", timeout=3) as response:
            paths = re.findall(rb'(?:src|href)="(/[^"?]+\.(?:js|css)(?:\?[^"]*)?)"', response.read())
        self.assertTrue(paths)
        for path in paths:
            with self.subTest(path=path), urllib.request.urlopen(self.url + path.decode(), timeout=3) as response:
                self.assertEqual(response.headers["Cache-Control"], "private, max-age=31536000, immutable")
                self.assertTrue(path.endswith(b"?v=" + hashlib.sha256(response.read()).hexdigest().encode()))

    def request(self, path, body=None, headers=None):
        request_headers = dict(headers or {})
        if body is not None:
            request_headers.setdefault("Content-Type", "application/json")
            request_headers.setdefault("X-Agent-Coord-Token", getattr(self, "token", ""))
        request = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None, headers=request_headers)
        try:
            response = urllib.request.urlopen(request, timeout=2)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            content = response.read().decode()
            return response.status, json.loads(content) if response.headers.get_content_type() == "application/json" else content

    def test_thread_instructions_are_validated_pinned_and_read_only_over_http(self):
        status, roles = self.request("/api/browser/roles?client=kimi&cwd=" + urllib.parse.quote(str(self.root)))
        self.assertEqual(status, 200)
        self.assertFalse(roles["supports_system_instructions"])
        self.assertEqual(self.request("/api/browser/roles")[0], 200)  # Workspace roles keep their route.
        self.assertTrue(self.request("/api/browser/config")[1]["threadInstructions"])
        starts = sum(method == "thread/start" for method, _ in self.sessions.rpc.calls)
        status, error = self.request("/api/browser/sessions", {"client": "kimi", "system_instructions": "Review only."})
        self.assertEqual(status, 400)
        self.assertIn("Kimi Code does not support", error["error"])
        self.assertEqual(sum(method == "thread/start" for method, _ in self.sessions.rpc.calls), starts)
        status, created = self.request("/api/browser/sessions", {"system_instructions": "Review only. Marker 5521."})
        self.assertEqual(status, 201)
        thread = created["session"]["thread_id"]
        self.assertNotIn("Marker 5521", json.dumps(self.request("/api/browser/sessions")[1]))
        detail = self.request("/api/browser/sessions/" + thread + "?limit=1", headers={"X-Agent-Coord-History-View": "recent"})[1]
        self.assertEqual(detail["session"]["instruction_binding"]["system_instructions"], "Review only. Marker 5521.")
        status, error = self.request("/api/browser/sessions/" + thread, {"system_instructions": "Changed."})
        self.assertEqual(status, 400)
        self.assertIn("fixed when it is created", error["error"])

    def test_failed_turn_review_reconciles_native_state_without_replaying_input(self):
        identity = self.sessions.create({"name": "Failure review"})["session"]["thread_id"]
        self.sessions.send(identity, {"message": "Perform operation"})
        turn = self.sessions.rpc.threads[identity]["turns"][-1]
        turn.update(status="failed", error={"message": "stream disconnected"})
        self.sessions._event({"method": "turn/completed", "params": {"threadId": identity, "turn": turn}})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=identity))
        path = f"/api/browser/sessions/{identity}/review-failed-turn"
        status, detail = self.request(path, {"turnId": turn["id"]})
        self.assertEqual(status, 200)
        self.assertFalse(detail["running"])
        self.assertEqual(detail["thread"]["turns"][-1]["status"], "failed")
        self.sessions.send(identity, {"message": "Inspect operation results"})
        self.assertEqual(self.request(path, {"turnId": turn["id"]})[0], 409)
        self.assertEqual(sum(method == "turn/start" for method, _ in self.sessions.rpc.calls), 2)

    def test_retired_transfer_input_route_returns_not_found(self):
        thread = self.request("/api/browser/sessions", {"cwd": str(self.root), "name": "Transfer"})[1]["session"]["thread_id"]
        status, result = self.request(
            f"/api/browser/sessions/{thread}/update-input",
            {"requestId": "retired-receipt", "message": "ordinary composer"},
        )
        self.assertEqual(status, 404)
        self.assertEqual(result, {"error": "not found"})

    def test_session_window_pagination_and_turn_full_expansion(self):
        thread = self.request("/api/browser/sessions", {"cwd": str(self.root), "name": "Paginated"})[1]["session"]["thread_id"]
        large_output = "output-line-" * 200
        turns = [
            {
                "id": f"turn-{index}",
                "status": "completed",
                "items": [
                    {"id": f"user-{index}", "type": "userMessage", "content": [{"type": "text", "text": f"Prompt {index}"}]},
                    {"id": f"cmd-{index}", "type": "commandExecution", "command": "ls", "status": "completed", "aggregatedOutput": large_output},
                    {"id": f"ans-{index}", "type": "agentMessage", "text": f"Answer {index}"},
                ],
            }
            for index in range(6)
        ]
        self.sessions._remember_thread({"id": thread, "turns": turns, "status": {"type": "idle"}})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread))

        with self.store._connection() as db:
            db.execute("""INSERT INTO turn_notification_context (thread_id, turn_key, origin, silent_completed)
                          VALUES (?, 'turn-2', 'schedule', 1)""", (thread,))

        for resident in (True, False):
            with self.subTest(resident=resident):
                if not resident:
                    self.sessions.histories.pop(thread, None)
                    self.sessions.loaded.discard(thread)
                status, page1 = self.request(f"/api/browser/sessions/{thread}?limit=2", headers={"X-Agent-Coord-History-View": "recent"})
                self.assertEqual(status, 200)
                self.assertEqual([t["id"] for t in page1["thread"]["turns"]], ["turn-4", "turn-5"])
                self.assertEqual(page1["thread"]["earlierTurns"], 4)
                self.assertEqual(page1["thread"]["beforeSeq"], 4)
                cmd_item = page1["thread"]["turns"][0]["items"][1]
                self.assertTrue(cmd_item["abridged"])
                if not resident:
                    self.assertEqual(cmd_item["blobRef"]["turnId"], "turn-4")

                status, page2 = self.request(
                    f"/api/browser/sessions/{thread}?before_seq={page1['thread']['beforeSeq']}&limit=2",
                    headers={"X-Agent-Coord-History-View": "recent"},
                )
                self.assertEqual(status, 200)
                self.assertEqual([t["id"] for t in page2["thread"]["turns"]], ["turn-2", "turn-3"])
                scheduled, user = page2["thread"]["turns"]
                self.assertEqual(scheduled["turnOrigin"], "schedule")
                self.assertIs(scheduled["silentCompletion"], True)
                self.assertNotIn("turnOrigin", user)
                self.assertNotIn("silentCompletion", user)
                self.assertEqual(page2["thread"]["earlierTurns"], 2)
                self.assertEqual(page2["thread"]["beforeSeq"], 2)

                status, expanded = self.request(f"/api/browser/sessions/{thread}/turns/turn-4/full")
                self.assertEqual(status, 200)
                self.assertEqual(expanded["turn"]["id"], "turn-4")
                self.assertEqual(expanded["turn"]["items"][1]["aggregatedOutput"], large_output)
                self.assertNotIn("abridged", expanded["turn"]["items"][1])

        self.assertEqual(self.request(f"/api/browser/sessions/{thread}/turns/missing-turn/full")[0], 404)

    def test_complete_command_output_is_streamed_from_its_file_in_ranges(self):
        thread = self.request("/api/browser/sessions", {"cwd": str(self.root), "name": "Output"})[1]["session"]["thread_id"]
        output = "".join(f"line {index} — ✓\n" for index in range(20000))
        turn = {"id": "turn-output", "status": "completed", "items": [
            {"id": "exec-1", "type": "commandExecution", "command": "rg x", "aggregatedOutput": output}]}
        self.sessions._remember_thread({"id": thread, "turns": [turn], "status": {"type": "idle"}})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread))
        status, expanded = self.request(f"/api/browser/sessions/{thread}/turns/turn-output/full")
        self.assertEqual(status, 200)
        item = expanded["turn"]["items"][0]
        encoded = output.encode("utf-8")
        self.assertEqual(item["outputRetention"]["storedBytes"], len(encoded))
        self.assertLess(len(item["aggregatedOutput"]), 70000)
        route = f"/api/browser/sessions/{thread}/turns/turn-output/items/exec-1/output"
        with urllib.request.urlopen(self.url + route, timeout=3) as response:
            self.assertEqual(response.headers["Content-Type"], "text/plain; charset=utf-8")
            self.assertEqual(int(response.headers["X-Agent-Coord-Output-Bytes"]), len(encoded))
            self.assertEqual(response.read(), encoded)
        with urllib.request.urlopen(self.url + route + "?offset=100&length=50", timeout=3) as response:
            self.assertEqual(response.read(), encoded[100:150])
        self.assertEqual(self.request(f"/api/browser/sessions/{thread}/turns/turn-output/items/missing/output")[0], 404)
        self.assertEqual(self.request(f"/api/browser/sessions/{thread}/turns/other/items/exec-1/output")[0], 404)
        self.assertEqual(self.request(f"/api/browser/sessions/{thread}/items/exec-1/output")[0], 404)
        self.assertEqual(self.request(route + "?offset=-1")[0], 400)
        self.assertEqual(self.request(route + "?unknown=1")[0], 400)

    def test_skill_catalog_requires_csrf_and_restricts_workspace_without_starting_a_turn(self):
        body = {"client": "codex", "cwd": str(self.root)}
        with patch.object(self.sessions.rpc, "request", return_value={"data": []}) as rpc:
            self.assertEqual(self.request("/api/browser/skills", body, {"X-Agent-Coord-Token": ""})[0], 403)
            self.assertEqual(self.request("/api/browser/skills", {**body, "cwd": str(self.root.parent)})[0], 400)
            self.assertEqual(self.request("/api/browser/skills", body), (200, {"data": []}))
            rpc.assert_called_once_with("skills/list", {"cwds": [str(self.root)], "forceReload": True})

    def test_database_contention_returns_json_without_replaying_operations(self):
        for operation, path, body in (
            ("list_work_threads", "/api/browser/threads?archived=false", None),
            ("submit", "/api/browser/sessions/example/messages", {"message": "Keep this draft"}),
        ):
            with self.subTest(operation=operation):
                with patch.object(self.sessions, operation, side_effect=sqlite3.OperationalError("database is locked")) as call:
                    status, result = self.request(path, body)
                self.assertEqual(status, 503)
                self.assertIn("busy", result["error"])
                if body is not None:
                    self.assertIn("before sending again", result["error"])
                self.assertEqual(call.call_count, 1)

    def test_send_trace_covers_lock_receipt_and_provider_without_input(self):
        identity = self.sessions.create({})["session"]["thread_id"]
        body = {"message": "Private prompt", "requestId": "private-key"}
        path = "/api/browser/sessions/" + identity + "/messages"
        request = urllib.request.Request(self.url + path, data=json.dumps(body).encode(),
                                         headers={"X-Agent-Coord-Token": self.token, "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)
            trace_id = response.headers["X-Ribbon-Field-Send-Trace"]
        self.assertEqual(self.request(path, body)[0], 200)
        first, replay = self.request("/api/browser/performance")[1]["send_traces"]
        self.assertEqual(first["id"], trace_id)
        self.assertNotEqual(first["id"], replay["id"])
        self.assertEqual(first["status"], 200)
        stages = [stage["name"] for stage in first["stages"]]
        for stage in ("receipt_reserve", "conversation_lock_wait", "preflight", "resume",
                      "provider_start", "accepted_input", "receipt_complete", "publish", "response"):
            self.assertIn(stage, stages)
        self.assertEqual(stages[stages.index("conversation_lock_wait") + 1], "conversation_locked")
        self.assertIn("send.provider_start", [span["name"] for span in first["spans"]])
        self.assertNotIn("provider_start", [stage["name"] for stage in replay["stages"]])
        self.assertAlmostEqual(sum(stage["duration_ms"] for stage in first["stages"]),
                               first["duration_ms"], delta=0.05)
        for private in (identity, body["message"], body["requestId"]):
            self.assertNotIn(private, json.dumps([first, replay]))

    def test_performance_reports_latency_and_errors_without_conversation_content(self):
        private_message = "private message excluded from metrics"
        with patch.object(self.sessions, "submit", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.request("/api/browser/sessions/example/messages", {"message": private_message})[0], 503)
        status, metrics = self.request("/api/browser/performance")
        self.assertLessEqual(metrics["thread_switch_interval_ms"], 1)
        self.assertEqual(status, 200)
        self.assertEqual(metrics["requests"]["send_acceptance"]["count"], 1)
        self.assertEqual(metrics["requests"]["send_acceptance"]["errors"], 1)
        self.assertEqual(metrics["send_traces"][0]["status"], 503)
        self.assertIn("p95_ms", metrics["writer_hold"])
        self.assertNotIn(private_message, json.dumps(metrics))

    def test_authorized_performance_request_refreshes_index_coverage(self):
        with patch.object(self.store.search_store, "status", wraps=self.store.search_store.status) as scan:
            self.assertEqual(self.request("/api/browser/performance", headers={"Host": "untrusted.invalid"})[0], 403)
            scan.assert_not_called()
            status, result = self.request("/api/browser/performance", headers={"X-Agent-Coord-Token": self.token})
            self.assertEqual(status, 200)
            scan.assert_called_once_with()
        self.assertIn("indexed_turns", result["search"])
        self.assertIn("size_bytes", result["search"])

    def test_database_contention_closes_event_stream_without_second_http_response(self):
        with patch.object(self.sessions, "snooze_notifications", side_effect=sqlite3.OperationalError("database is locked")):
            with urllib.request.urlopen(self.url + "/api/browser/events", timeout=3) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers.get_content_type(), "text/event-stream")
                self.assertEqual(response.read().decode(), "retry: 1500\n\n")

    def test_conversation_search_scope_and_no_provider_resume(self):
        for identity, directory, placement in (("here", self.root, "now"), ("closed", self.root, "archived"),
                                                ("elsewhere", self.root.parent / "other-workspace", "now")):
            self.store.register(session_id=identity, client="codex", cwd=str(directory), name="Unrelated title")
            self.store.threads.update(identity, attention=placement)
            history = {"turns": [{"id": "turn", "status": "completed", "items": [{"id": "item", "type": "userMessage",
                "content": [{"type": "text", "text": "Could Jev help?"}]}]}]}
            self.store.transcripts.save_turns(identity, history)
        self.assertTrue(self.store.search_store.flush())
        with patch.object(self.sessions, "read", side_effect=AssertionError("Search resumed a provider")):
            status, all_results = self.request("/api/browser/search?q=jev&my_messages=true")
            self.assertEqual(status, 200)
            self.assertEqual({t["thread_id"] for t in all_results["items"]}, {"here", "closed"})
            self.assertEqual(all_results["coverage"]["threads"], 2)
            status, current = self.request("/api/browser/search?q=jev&scope=current&show=archived")
            self.assertEqual([t["thread_id"] for t in current["items"]], ["closed"])
            self.assertEqual(self.request("/api/browser/search?q=jev&scope=bad")[0], 400)
        for asset in ("/conversation-search.js", "/conversation-search.css"):
            self.assertEqual(self.request(asset)[0], 200)

    def test_search_all_projects_ignores_view_filters_but_preserves_server_boundary(self):
        from urllib.parse import urlencode
        for identity, directory, placement in (("selected", self.root, "now"),
                ("nested", self.root / "nested", "archived"),
                ("outside", self.root.parent / "outside", "now")):
            self.store.register(session_id=identity, client="codex", cwd=str(directory), name="Search target")
            self.store.threads.update(identity, attention=placement)
        filters = {"q": "search target", "project_cwd": str(self.root),
                   "phase": "planning", "show": "later", "project": "unrelated"}
        with patch.object(self.sessions, "read", side_effect=AssertionError("Search resumed a provider")):
            status, selected = self.request("/api/browser/search?" + urlencode({**filters, "scope": "all"}))
            self.assertEqual(status, 200)
            self.assertEqual([t["thread_id"] for t in selected["items"]], ["selected"])
            status, expanded = self.request("/api/browser/search?" + urlencode({**filters, "scope": "all_projects"}))
            self.assertEqual(status, 200)
            self.assertEqual({t["thread_id"] for t in expanded["items"]}, {"selected", "nested"})
            self.assertEqual(expanded["coverage"]["threads"], 2)
            with patch.object(self.sessions, "cwd", None):
                status, unrestricted = self.request("/api/browser/search?" + urlencode({**filters, "scope": "all_projects"}))
                self.assertEqual(status, 200)
                self.assertEqual({t["thread_id"] for t in unrestricted["items"]}, {"selected", "nested", "outside"})

    def test_session_model_commands_and_yolo_over_http(self):
        status, created = self.request("/api/browser/sessions", {"name": "Settings", "yolo": True})
        self.assertEqual(status, 201)
        path = "/api/browser/sessions/" + created["session"]["thread_id"]
        self.assertTrue(created["session"]["yolo"])
        self.assertEqual(created["session"]["model"], "available-model")
        status, changed = self.request(path + "/messages", {"message": "/model other-model low"})
        self.assertEqual(status, 200)
        self.assertIn("Next message", changed["command"]["message"])
        detail = self.request(path)[1]
        self.assertFalse(detail["running"])
        self.assertEqual(detail["thread"]["turns"], [])
        self.assertEqual((detail["session"]["model"], detail["session"]["effort"]), ("other-model", "low"))
        self.assertEqual(self.request(path + "/messages", {"message": "/effort unsupported"})[0], 400)
        self.assertEqual(self.request(path, {"model": "available-model", "effort": "high"})[0], 200)
        self.assertEqual(self.request(path + "/messages", {"message": "Begin"})[0], 200)
        # During a turn the command waits in the queue; the pickers' endpoint still refuses.
        status, queued = self.request(path + "/messages", {"message": "/effort medium"})
        self.assertEqual((status, queued["queued"], queued["queuedReason"]), (200, True, "turn"))
        self.assertEqual(self.request(path, {"effort": "medium"})[0], 409)
        detail = self.request(path)[1]
        self.assertEqual(detail["session"]["effort"], "high")
        self.assertEqual([item["message"] for item in detail["queuedMessages"]], ["/effort medium"])
        self.assertEqual(self.request(path + "/messages", {"message": "/effort unsupported"})[0], 400)
        self.assertEqual(self.request("/api/browser/sessions", {"yolo": "true"})[0], 400)

    def test_routed_closed_thread_appears_in_now_and_can_receive_direct_input(self):
        thread = self.request("/api/browser/sessions", {"name": "Specialist"})[1]["session"]["thread_id"]
        self.sessions.close_work_thread(thread)
        self.sessions.inbox_wake.pause(thread, "Keep provider execution paused")
        self.store.register(session_id="dispatcher", client="codex", cwd=str(self.root))
        cursor = message_cursor(self.store)
        self.store.send_message(sender_session_id="dispatcher", recipient_session_id=thread,
                                body="Please take the next request", classification="action_required")
        # The ordinary message event refreshes the overview even without a turn.
        _, events = message_changes(self.store, cursor, str(self.root))
        self.assertIn({"method": "coordination/messages", "params": {"threadId": thread}}, events)
        visible = self.request("/api/browser/threads")[1]["data"]
        self.assertEqual(next(t for t in visible if t["thread_id"] == thread)["attention"], "now")
        self.assertEqual(self.request("/api/browser/threads?archived=true")[1]["data"], [])
        self.assertEqual([t["thread_id"] for t in self.sessions.list_sessions()], [thread])
        self.assertEqual(self.sessions.list_sessions(archived=True), [])
        path = "/api/browser/sessions/" + thread
        detail = self.request(path)[1]
        self.assertEqual(detail["work_thread"]["attention"], "now")
        self.assertTrue(detail["session"]["archived"])
        self.assertFalse(detail["running"])
        self.assertEqual(self.request(path + "/messages", {"message": "My revision"})[0], 200)
        detail = self.request(path)[1]
        self.assertFalse(detail["session"]["archived"])
        self.assertTrue(detail["running"])

    def test_resume_inbox_requires_app_authorization_and_current_message(self):
        thread = self.request("/api/browser/sessions", {"name": "Paused conversation"})[1]["session"]["thread_id"]
        path = "/api/browser/threads/" + thread
        self.sessions.inbox_wake.pause(thread, "Provider delivery is uncertain.", kind="uncertain", message_id=17)
        shown = self.request(path)[1]
        self.assertEqual(shown["wake_message_id"], 17)
        self.assertTrue(shown["wake_paused"])
        endpoint = path + "/resume-inbox"
        self.assertEqual(self.request(endpoint, {"expected_message_id": 17}, {"X-Agent-Coord-Token": "wrong"})[0], 403)
        self.assertEqual(self.request(endpoint, {"expected_message_id": 18})[0], 400)
        self.assertEqual(self.request(endpoint, {"expected_message_id": 17, "requester": "other"})[0], 400)
        self.assertTrue(self.request(path)[1]["wake_paused"])
        status, result = self.request(endpoint, {"expected_message_id": 17})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["state"], "ready")
        self.assertFalse(self.request(path)[1]["wake_paused"])
        self.assertEqual(self.request(endpoint, {"expected_message_id": 17})[0], 400)

    def test_fork_over_http_preserves_parent_and_rejects_invalid_requests(self):
        parent = self.request("/api/browser/sessions", {"name": "Source"})[1]["session"]["thread_id"]
        path = "/api/browser/threads/" + parent + "/fork"
        self.assertEqual(self.request(path, {}, {"X-Agent-Coord-Token": "wrong"})[0], 403)
        self.assertEqual(self.request(path, {"threadId": "other"})[0], 400)
        status, fork = self.request(path, {})
        self.assertEqual(status, 200)
        self.assertNotEqual(fork["thread_id"], parent)
        self.assertEqual(fork["forked_from_thread_id"], parent)
        detail = self.request("/api/browser/sessions/" + fork["thread_id"])[1]
        self.assertEqual(detail["work_thread"]["forked_from"]["title"], "Source")
        self.assertFalse(detail["running"])
        self.assertFalse(any(m == "turn/start" for m, _ in self.sessions.rpc.calls))
        self.sessions.send(parent, {"message": "Working"})
        self.assertEqual(self.request(path, {})[0], 409)

    def test_browser_steering_and_stale_turn_over_http(self):
        status, created = self.request("/api/browser/sessions", {"name": "Steering"})
        self.assertEqual(status, 201)
        path = "/api/browser/sessions/" + created["session"]["thread_id"]
        status, started = self.request(path + "/messages", {"message": "Begin"})
        self.assertEqual(status, 200)
        turn_id = started["turn"]["id"]
        status, steered = self.request(path + "/messages", {"message": "Focus on the UI", "expectedTurnId": turn_id})
        self.assertEqual(status, 200)
        self.assertEqual(steered["turnId"], turn_id)
        detail = self.request(path)[1]
        self.assertTrue(detail["running"])
        self.assertEqual(len(detail["thread"]["turns"]), 1)
        self.assertEqual(detail["thread"]["turns"][0]["items"][-1]["content"][0]["text"], "Focus on the UI")
        self.assertEqual(self.request(path + "/interrupt", {})[0], 200)
        self.assertEqual(self.request(path + "/messages", {"message": "Late steering", "expectedTurnId": turn_id})[0], 409)
        self.assertEqual(len(self.request(path)[1]["thread"]["turns"]), 1)
        self.assertEqual(self.request(path + "/messages", {"message": "Next turn"})[0], 200)

    def test_uncertain_submission_has_a_distinct_http_error_code(self):
        from agent_coord.submission_receipts import SubmissionUncertainError
        with patch.object(self.server.browser_sessions, "submit", side_effect=SubmissionUncertainError("Acceptance unknown")):
            status, result = self.request("/api/browser/sessions/example/messages", {"message": "Keep this input"})
        self.assertEqual(status, 409)
        self.assertEqual(result, {"error": "Acceptance unknown", "code": "submission_uncertain"})

    def test_queue_messages_cancel_and_resume_over_http(self):
        status, created = self.request("/api/browser/sessions", {"name": "Queue"})
        self.assertEqual(status, 201)
        path = "/api/browser/sessions/" + created["session"]["thread_id"]
        self.assertEqual(self.request(path + "/messages", {"message": "Begin"})[0], 200)
        status, queued = self.request(path + "/queue", {"message": "Follow-up"})
        self.assertEqual(status, 200)
        self.assertTrue(queued["queued"])
        detail = self.request(path)[1]
        self.assertEqual(detail["queuedMessages"][0]["message"], "Follow-up")
        self.assertEqual(len(detail["thread"]["turns"]), 1)
        self.assertEqual(self.request(path + "/queue", {"action": "cancel", "id": queued["id"]})[0], 200)
        self.assertEqual(self.request(path)[1]["queuedMessages"], [])
        self.assertEqual(self.request(path + "/queue", {"message": "Retained"})[0], 200)
        self.assertEqual(self.request(path + "/interrupt", {})[0], 200)
        self.assertEqual(self.request(path)[1]["queuedMessages"][0]["state"], "paused")
        self.assertEqual(self.request(path + "/queue", {"action": "resume"})[0], 200)
        with self.sessions.changed:
            self.assertTrue(self.sessions.changed.wait_for(lambda: not self.sessions.queue.list(created["session"]["thread_id"]), timeout=5))
        self.assertEqual(len(self.request(path)[1]["thread"]["turns"]), 2)
        self.assertEqual(self.request(path + "/queue", {"message": "Denied"}, {"X-Agent-Coord-Token": "wrong"})[0], 403)

    def test_settings_page_serves_preferences_without_a_second_workspace(self):
        status, settings = self.request("/settings")
        self.assertEqual(status, 200)
        for control in ("settings-theme", "notifications", "speech-settings", "remote-settings", "choose-file-editor"):
            self.assertIn('id="' + control + '"', settings)
        self.assertNotIn('src="/app.js"', settings)
        for asset in ("/settings.js", "/settings.css", "/speech.js", "/remote-access.js"):
            self.assertEqual(self.request(asset)[0], 200)
        for path in ("/settings", "/settings.js", "/settings.css"):
            self.assertEqual(self.request(path, headers={"Host": "attacker.example"})[0], 403)
        for path, framed in (("/settings", False), ("/settings?embedded=0", False), ("/settings?embedded=1", True)):
            with urllib.request.urlopen(self.url + path, timeout=2) as response:
                self.assertEqual(response.headers["X-Frame-Options"], "SAMEORIGIN" if framed else "DENY")
                self.assertIn("frame-ancestors " + ("'self'" if framed else "'none'"), response.headers["Content-Security-Policy"])

    def test_browser_create_chat_interrupt_archive_and_restore(self):
        status, shell = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("New session", shell)
        self.assertEqual(self.request("/app.js")[0], 200)
        self.assertEqual(self.request("/dist/app.js")[0], 200)
        self.assertEqual(self.request("/dist/app.css")[0], 200)
        self.assertEqual(self.request("/slash-commands.js")[0], 200)
        self.assertIn('rel="preload" as="script" href="/dist/app.js?v=', shell)
        self.assertIn('href="/dist/app.css?v=', shell)
        self.assertIn('aria-controls="slash-commands"', shell)
        self.assertEqual(self.request("/styles.css")[0], 200)
        self.assertEqual(self.request("/mobile-chat.js")[0], 200)
        self.assertEqual(self.request("/filter-menu.js")[0], 200)
        self.assertEqual(self.request("/filter-menu.css")[0], 200)
        self.assertIn('id="filter-menu"', shell)
        self.assertIn('id="repository"', shell)
        self.assertIn('id="project"', shell)
        self.assertEqual(self.request("/markdown.js")[0], 200)
        monitor = self.request("/monitor")[1]
        self.assertIn('src="/markdown.js"', monitor)
        self.assertIn("messageMarkdown.render(m.body)", monitor)
        status, result = self.request("/api/browser/sessions", {"name": "Browser workflow"})
        self.assertEqual(status, 201)
        path = "/api/browser/sessions/" + result["session"]["thread_id"]
        self.assertEqual(self.request(path + "/messages", {"message": "Hello"})[0], 200)
        self.assertEqual(self.request(path + "/messages", {"message": "Follow-up instruction"})[0], 200)
        self.assertTrue(self.request(path)[1]["running"])
        self.assertEqual(self.request(path + "/interrupt", {})[0], 200)
        self.assertEqual(self.request(path, {"archived": True})[0], 200)
        self.assertEqual(self.request("/api/browser/sessions")[1]["data"], [])
        self.assertEqual(self.request(path, {"archived": False})[0], 200)

    def test_mutations_require_same_origin_and_token(self):
        for headers in [{"X-Agent-Coord-Token": ""}, {"X-Agent-Coord-Token": "wrong"}, {"Origin": "https://attacker.example"}, {"Host": "attacker.example"}, {"Sec-Fetch-Site": "cross-site"}]:
            self.assertEqual(self.request("/api/browser/sessions", {}, headers)[0], 403)
        self.assertEqual(self.sessions.rpc.calls, [])
        self.assertEqual(self.request("/api/browser/config", headers={"Host": "attacker.example"})[0], 403)

    def test_parent_workspace_offers_child_repositories_and_keeps_created_session_visible(self):
        repo = self.root / "repo"
        (repo / ".git").mkdir(parents=True)
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        self.store.register(session_id="outside", client="codex", cwd=outside.name)
        self.assertEqual(self.request("/api/browser/config")[1]["workspaceRoot"], str(self.root))
        status, choices = self.request("/api/browser/workspaces")
        self.assertEqual(status, 200)
        self.assertEqual({item["cwd"] for item in choices["data"]}, {str(self.root), str(repo)})
        self.assertEqual(self.sessions.rpc.calls, [])
        status, result = self.request("/api/browser/sessions", {"cwd": str(repo)})
        self.assertEqual(status, 201)
        thread_id = result["session"]["thread_id"]
        self.assertEqual(result["session"]["cwd"], str(repo))
        self.assertEqual(self.request("/api/browser/sessions/" + thread_id)[0], 200)
        for route in ("sessions", "threads"):
            self.assertEqual([item["thread_id"] for item in self.request("/api/browser/" + route)[1]["data"]], [thread_id])
        self.assertEqual([item["session_id"] for item in self.request("/api/snapshot")[1]["parents"]], [thread_id])
        self.assertEqual(self.request("/api/browser/sessions", {"cwd": outside.name})[0], 400)

    def test_invalid_requests_do_not_start_codex(self):
        self.assertEqual(self.request("/api/browser/sessions", [], {})[0], 400)
        self.assertEqual(self.request("/api/browser/sessions", {}, {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request("/api/browser/sessions", {"name": "x" * 140000})[0], 413)
        self.assertEqual(self.sessions.rpc.calls, [])

    def test_open_folder_validates_path_and_detects_repository_without_starting_a_session(self):
        repo = self.root / "repo"
        (repo / ".git").mkdir(parents=True)
        nested = repo / "src"
        nested.mkdir()
        status, result = self.request("/api/browser/workspaces/open", {"path": str(nested)})
        self.assertEqual(status, 200)
        self.assertEqual(result["cwd"], str(nested))
        self.assertEqual(result["repository"]["root"], str(repo))
        status, plain = self.request("/api/browser/workspaces/open", {"path": str(self.root)})
        self.assertEqual(status, 200)
        self.assertIsNone(plain["repository"])
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        for path in (outside.name, str(repo / "missing"), "repo", "", None):
            self.assertEqual(self.request("/api/browser/workspaces/open", {"path": path})[0], 400)
        self.assertEqual(self.request("/api/browser/workspaces/open", {"path": str(repo)},
                                     {"X-Agent-Coord-Token": "bad"})[0], 403)
        self.assertEqual(self.sessions.rpc.calls, [])
        self.assertEqual(self.store.threads.list(), [])

    def test_desktop_project_tabs_are_shared_with_remote_clients(self):
        first = self.root / "first"
        second = self.root / "second"
        third = self.root / "third"
        for path in (first, second, third):
            path.mkdir()
        route = "/api/browser/desktop-projects"
        status, projects = self.request(route, {
            "windowId": "window-a", "projects": [str(first), str(second)], "active": str(second),
        })
        self.assertEqual(status, 200)
        self.assertEqual(projects, {"projects": [str(first), str(second)], "active": str(second)})
        status, projects = self.request(route, {
            "windowId": "window-b", "projects": [str(third), str(first)], "active": str(third),
        })
        self.assertEqual(status, 200)
        self.assertEqual(projects, {"projects": [str(first), str(second), str(third)], "active": str(third)})
        self.assertEqual(self.request(route)[1], projects)
        self.assertEqual(self.request(route, {
            "windowId": "window-b", "projects": [], "active": "",
        })[1], {"projects": [str(first), str(second)], "active": str(second)})
        self.assertEqual(self.request(route, {
            "windowId": "window-a", "projects": [str(first)], "active": str(second),
        })[0], 400)
        self.assertEqual(self.request(route, {
            "windowId": "window-a", "projects": [None], "active": "",
        })[0], 400)

    def test_orchestrating_checkpoint_round_trips_through_api(self):
        self.store.register(session_id="dispatcher", client="codex", cwd=str(self.root))
        path = "/api/browser/threads/dispatcher"
        payload = {"phase": "orchestrating", "summary": "Coordinating release specialists.",
                   "next_actor": "external", "next_action": "Wait for specialist validation."}
        status, saved = self.request(path + "/checkpoint", payload)
        self.assertEqual(status, 200)
        self.assertEqual(saved["work_phase"], "orchestrating")
        current = next(t for t in self.request("/api/browser/threads")[1]["data"] if t["thread_id"] == "dispatcher")
        self.assertEqual(current["checkpoint"]["phase"], "orchestrating")
        self.assertEqual(current["checkpoint"]["next_actor"], "external")
        self.assertEqual(current["attention"], "now")
        self.assertEqual(self.sessions.rpc.calls, [])

    def test_thread_metadata_checkpoint_links_and_attention_over_http(self):
        self.store.register(session_id="terminal", client="codex", cwd=str(self.root))
        path = "/api/browser/threads/terminal"
        self.assertEqual(self.request(path, {"attention": "later"})[0], 200)
        self.assertEqual(self.request(path + "/checkpoint", {"phase": "investigation", "summary": "An answer worth revisiting."})[0], 200)
        status, result = self.request(path + "/links", {"kind": "document", "target": "notes.md"})
        self.assertEqual(status, 200)
        self.assertEqual(result["links"][0]["target"], str(self.root / "notes.md"))
        link_id = result["links"][0]["id"]
        self.assertEqual(self.request(path + "/links", {"remove": link_id})[1]["links"], [])
        threads = self.request("/api/browser/threads")[1]["data"]
        self.assertEqual(threads[0]["attention"], "later")
        self.assertEqual(threads[0]["checkpoint"]["summary"], "An answer worth revisiting.")
        self.assertEqual(self.sessions.rpc.calls, [])
        self.assertEqual(self.request(path, {"attention": "archived"}, {"X-Agent-Coord-Token": "wrong"})[0], 403)
        self.assertEqual(self.request(path, {"attention": []})[0], 400)
        self.assertEqual(self.request(path + "/links", {"kind": "document", "target": "javascript:alert(1)"})[0], 400)
        self.assertEqual(self.request(path, {"attention": "archived"})[0], 200)
        self.assertEqual(self.request("/api/browser/threads")[1]["data"], [])
        self.assertEqual(len(self.request("/api/browser/threads?archived=true")[1]["data"]), 1)

    def test_static_bundle_dist_and_tokens_serving_and_digest_injection(self):
        from agent_coord import ui

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "dist").mkdir()
            (root / "tokens.css").write_bytes(b":root { --space-1: 4px; }")
            (root / "dist/app.css").write_bytes(b".bundled { display: grid; }")
            (root / "dist/app.js").write_bytes(b"console.log('bundled');")
            (root / "dist/app.js.map").write_bytes(b'{"version":3,"sources":["app.js"]}')
            (root / "dist/app.css.map").write_bytes(b'{"version":3,"sources":["app.css"]}')
            (root / "index.html").write_bytes(
                b'<link rel="stylesheet" href="/tokens.css">'
                b'<link rel="stylesheet" href="/dist/app.css">'
                b'<script src="/dist/app.js" defer></script>'
            )
            outside = Path(directory).parent / f"escape-{root.name}.js"
            outside.write_bytes(b"secret")
            self.addCleanup(lambda: outside.unlink(missing_ok=True))

            def raw_get(path):
                req = urllib.request.Request(self.url + path)
                try:
                    resp = urllib.request.urlopen(req, timeout=3)
                except urllib.error.HTTPError as exc:
                    resp = exc
                with resp:
                    return resp.status, resp.headers["Content-Type"], resp.headers["Cache-Control"], resp.read()

            with patch.object(ui, "_WEB_ROOT", root):
                status, _, policy, html = raw_get("/")
                self.assertEqual((status, policy), (200, "no-store"))
                refs = [m.decode() for m in re.findall(rb'(?:src|href)="([^"]+)"', html)]
                self.assertEqual(len(refs), 3)
                expected_types = {
                    "/tokens.css": "text/css; charset=utf-8",
                    "/dist/app.css": "text/css; charset=utf-8",
                    "/dist/app.js": "application/javascript; charset=utf-8",
                }
                for ref in refs:
                    base_path = ref.split("?")[0]
                    status, ctype, cache_ctl, body = raw_get(ref)
                    self.assertEqual(status, 200)
                    self.assertEqual(ctype, expected_types[base_path])
                    self.assertEqual(cache_ctl, "private, max-age=31536000, immutable")
                    self.assertTrue(ref.endswith("?v=" + hashlib.sha256(body).hexdigest()))

                for map_path in ("/dist/app.js.map", "/dist/app.css.map"):
                    status, ctype, cache_ctl, body = raw_get(map_path)
                    self.assertEqual(status, 200)
                    self.assertEqual(ctype, "application/json; charset=utf-8")
                    self.assertEqual(cache_ctl, "no-store")
                    self.assertEqual(json.loads(body)["version"], 3)

                # Symlink escape and traversal attempts must never escape _WEB_ROOT.
                (root / "dist/app.js").unlink()
                (root / "dist/app.js").symlink_to(outside)
                self.assertEqual(raw_get("/dist/app.js")[0], 404)
                self.assertEqual(raw_get("/dist/../index.html")[0], 404)

    def test_notification_presentation_preference_persists_and_validates_input(self):
        config = "/api/browser/config"
        preferences = "/api/browser/notifications/preferences"
        self.assertTrue(self.request(config)[1]["notificationPreferences"]["distinguish_standing"])
        self.assertEqual(self.request(preferences, {"distinguish_standing": "false"})[0], 400)
        self.assertEqual(self.request(preferences, {"distinguish_standing": False}),
                         (200, {"distinguish_standing": False}))
        self.assertFalse(self.request(config)[1]["notificationPreferences"]["distinguish_standing"])

    def test_antigravity_compaction_threshold_persists_validates_and_resets(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("AGENT_COORD_ANTIGRAVITY_AUTO_COMPACT_TOKENS", None)
        config = "/api/browser/config"
        route = "/api/browser/antigravity/compaction"
        initial = self.request(config)[1]["antigravityCompaction"]
        self.assertEqual((initial["enabled"], initial["threshold_tokens"], initial["custom"], initial["environment_tokens"]),
                         (True, 750_000, False, None))
        self.assertEqual(self.request(route)[1], initial)
        for body in ({"threshold_tokens": 99_999}, {"threshold_tokens": 1_048_577}, {"threshold_tokens": -1},
                     {"threshold_tokens": "500000"}, {"threshold_tokens": True}, {"threshold_tokens": 500_000.0},
                     {"threshold_tokens": 500_000, "extra": 1}, {}, {"enabled": 1}):
            self.assertEqual(self.request(route, body)[0], 400, body)
        status, saved = self.request(route, {"threshold_tokens": 500_000})
        self.assertEqual((status, saved["threshold_tokens"], saved["custom"]), (200, 500_000, True))
        self.assertEqual(self.request(config)[1]["antigravityCompaction"]["threshold_tokens"], 500_000)
        off = self.request(route, {"enabled": False})[1]
        self.assertEqual((off["enabled"], off["threshold_tokens"], off["effective_tokens"]), (False, 500_000, 0))
        self.assertFalse(self.request(config)[1]["antigravityCompaction"]["enabled"])
        reset = self.request(route, {"enabled": True, "threshold_tokens": None})[1]
        self.assertEqual((reset["enabled"], reset["threshold_tokens"], reset["custom"]), (True, 750_000, False))

    def test_thread_state_changes_over_http_are_recorded_as_the_users(self):
        status, created = self.request("/api/browser/sessions", {"name": "Audited"})
        self.assertEqual(status, 201)
        thread = created["session"]["thread_id"]
        for body in ({"quiet": True}, {"pinned": True}, {"attention": "later"}, {"quiet": True}):
            self.assertEqual(self.request(f"/api/browser/threads/{thread}", body)[0], 200, body)
        with self.store.reading(), self.store._connection() as db:
            rows = [dict(row) for row in db.execute(
                "SELECT actor, source, details_json FROM activity_events WHERE kind='thread_state_changed' AND thread_id=?"
                " ORDER BY sequence", (thread,))]
        self.assertEqual([(row["actor"], row["source"]) for row in rows], [("human", "browser_ui")] * 3)
        self.assertEqual([sorted(json.loads(row["details_json"])["changes"]) for row in rows],
                         [["quiet"], ["pinned"], ["attention"]])

    def test_quiet_submission_on_create_messages_and_queue_over_http(self):
        # 1. Create with quiet: True
        status, created = self.request("/api/browser/sessions", {"name": "Quiet create", "quiet": True})
        self.assertEqual(status, 201)
        quiet_id = created["session"]["thread_id"]
        self.assertTrue(self.request(f"/api/browser/threads/{quiet_id}")[1]["quiet"])

        # Invalid quiet on create is rejected without starting provider session.
        calls_before = len(self.sessions.rpc.calls)
        self.assertEqual(self.request("/api/browser/sessions", {"name": "Bad quiet", "quiet": "yes"})[0], 400)
        self.assertEqual(len(self.sessions.rpc.calls), calls_before)

        # 2. Fire-and-forget quiet: True on /messages
        status, ordinary = self.request("/api/browser/sessions", {"name": "Composer quiet"})
        self.assertEqual(status, 201)
        msg_id = ordinary["session"]["thread_id"]
        self.assertFalse(self.request(f"/api/browser/threads/{msg_id}")[1]["quiet"])
        self.assertEqual(
            self.request(f"/api/browser/sessions/{msg_id}/messages", {"message": "Bad", "quiet": 1})[0],
            400,
        )
        self.sessions.rpc.fast_turn = True
        status, sent = self.request(
            f"/api/browser/sessions/{msg_id}/messages",
            {"message": "Run in background", "quiet": True},
        )
        self.assertEqual(status, 200, sent)
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=msg_id))
        thread_after = self.request(f"/api/browser/threads/{msg_id}")[1]
        self.assertTrue(thread_after["quiet"])
        self.assertFalse(thread_after["needs_attention"])
        self.assertEqual(self.sessions.completions_after(0)["events"], [])

        # 3. Quiet: True on /queue while a turn is running
        self.sessions.rpc.fast_turn = False
        status, q_created = self.request("/api/browser/sessions", {"name": "Queue quiet"})
        q_id = q_created["session"]["thread_id"]
        self.assertEqual(self.request(f"/api/browser/sessions/{q_id}/messages", {"message": "First"})[0], 200)
        self.assertFalse(self.request(f"/api/browser/threads/{q_id}")[1]["quiet"])
        status, queued = self.request(
            f"/api/browser/sessions/{q_id}/queue",
            {"message": "Queued quiet follow-up", "quiet": True},
        )
        self.assertEqual(status, 200, queued)
        self.assertTrue(self.request(f"/api/browser/threads/{q_id}")[1]["quiet"])

    def test_cross_repo_workspaces_and_shared_groups_across_routes(self):
        with tempfile.TemporaryDirectory() as other_parent:
            external_repo = Path(other_parent).resolve() / "service-b"
            (external_repo / ".git").mkdir(parents=True)
            (external_repo / "report.html").write_text("<!doctype html><title>Service B</title>")
            local_repo = self.root / "service-a"
            (local_repo / ".git").mkdir(parents=True)

            # Create an unscoped cross-repo Group and assign threads from both repos to it.
            status, group = self.request("/api/browser/projects", {"name": "Cross-repo launch", "cwd": None})
            self.assertEqual(status, 201, group)
            self.assertIsNone(group["cwd"])

            local_id = self.request("/api/browser/sessions", {"cwd": str(local_repo), "project_id": group["id"]})[1]["session"]["thread_id"]
            self.store.register(session_id="cross-repo-ext", client="claude", cwd=str(external_repo), name="Service B worker")
            self.store.threads.ensure("cross-repo-ext")
            self.sessions.activity.record("message_submitted", "cross-repo-ext")

            # Assigning an external repo thread into the shared Group succeeds and unlocks all read/open routes!
            status, assigned = self.request("/api/browser/threads/cross-repo-ext", {"project_id": group["id"]})
            self.assertEqual(status, 200, assigned)
            self.assertEqual(assigned["project_id"], group["id"])

            listed_ids = {t["thread_id"] for t in self.request("/api/browser/threads")[1]["data"]}
            self.assertIn(local_id, listed_ids)
            self.assertIn("cross-repo-ext", listed_ids)

            for route in (
                "/api/browser/conversations/cross-repo-ext/open",
                "/api/browser/sessions/cross-repo-ext",
                "/api/browser/threads/cross-repo-ext",
                "/api/browser/threads/cross-repo-ext/agent-tree",
                "/api/browser/threads/cross-repo-ext/messages",
                "/api/browser/threads/cross-repo-ext/close-when-done",
                "/api/browser/html-preview?thread=cross-repo-ext&path=report.html",
                "/api/browser/activity/history?thread_id=cross-repo-ext",
            ):
                with self.subTest(route=route):
                    status, payload = self.request(route)
                    self.assertEqual(status, 200, payload)

            # Registering a second repository also enables launching browser sessions directly in it (including /sidecars).
            second_ext = Path(other_parent).resolve() / "service-c"
            (second_ext / ".git").mkdir(parents=True)
            (second_ext / "preview.html").write_text("<!doctype html><title>Service C</title>")
            self.assertEqual(self.request("/api/browser/repositories", {"path": str(second_ext)})[0], 201)
            status, created_ext = self.request("/api/browser/sessions", {"cwd": str(second_ext), "project_id": group["id"]})
            self.assertEqual(status, 201, created_ext)
            ext_session_id = created_ext["session"]["thread_id"]
            for app_route in (
                f"/api/browser/conversations/{ext_session_id}/open",
                f"/api/browser/threads/{ext_session_id}/sidecars",
                f"/api/browser/html-preview?thread={ext_session_id}&path=preview.html",
            ):
                with self.subTest(app_route=app_route):
                    status, payload = self.request(app_route)
                    self.assertEqual(status, 200, payload)


if __name__ == "__main__":
    unittest.main()
