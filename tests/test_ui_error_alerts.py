from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from test_codex_app_server import FakeCodex
from agent_coord import ui_error_alerts as alerts
from agent_coord.cli import _parser, run as cli_run
from agent_coord.codex_app_server import BrowserBusyError, BrowserSessions
from agent_coord.store import CoordinationError, CoordinationStore
from agent_coord.ui import make_ui_server

THREAD = "0199aa11-2222-7333-8444-555566667777"
OTHER_THREAD = "0199bb11-2222-7333-8444-555566667777"
ROLLOUT_MISSING = "no rollout found for thread id "


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class AlertIdentityTests(unittest.TestCase):
    def test_fingerprint_ignores_identifiers_numbers_and_paths(self):
        first = alerts.fingerprint("server_api", f"/api/browser/sessions/{THREAD}/messages", "CoordinationError",
                                   ROLLOUT_MISSING + THREAD)
        second = alerts.fingerprint("server_api", f"/api/browser/sessions/{OTHER_THREAD}/messages?recent=1",
                                    "CoordinationError", ROLLOUT_MISSING + OTHER_THREAD)
        self.assertEqual(first, second)
        self.assertEqual(len(first), alerts.FINGERPRINT_LENGTH)
        self.assertEqual(alerts.normalize_route(f"/api/browser/threads/{THREAD}/turns/42/output"),
                         "/api/browser/threads/{id}/turns/{id}/output")
        self.assertEqual(alerts.normalize_route("/api/browser/threads/app-agent%3Arequest/sidecars"),
                         "/api/browser/threads/{id}/sidecars")
        self.assertEqual(alerts.normalize_route("/api/browser/coordination-metrics/refresh"),
                         "/api/browser/coordination-metrics/refresh")
        self.assertEqual(
            alerts.normalize_message("Could not read /Users/someone/.codex/sessions/2026/a.jsonl after 3 attempts (0x1f9a2b3c)"),
            "Could not read <path> after <n> attempts (<id>)")
        for changed in (("client_toast", "/api/browser/sessions/x/messages", "CoordinationError", ROLLOUT_MISSING),
                        ("server_api", "/api/browser/threads/x/close", "CoordinationError", ROLLOUT_MISSING),
                        ("server_api", "/api/browser/sessions/x/messages", "OSError", ROLLOUT_MISSING),
                        ("server_api", "/api/browser/sessions/x/messages", "CoordinationError", "Provider unavailable.")):
            self.assertNotEqual(alerts.fingerprint(*changed), alerts.fingerprint(
                "server_api", "/api/browser/sessions/x/messages", "CoordinationError", ROLLOUT_MISSING))

    def test_classification_separates_contention_input_and_defects(self):
        session = f"/api/browser/sessions/{THREAD}"
        cases = [
            ("server_api", "BrowserBusyError", 409, "Stop the running turn before archiving this session.", "busy"),
            ("server_api", "OperationalError", 503, "Ribbon Field is busy. Try again shortly.", "busy"),
            ("server_api", "OperationalError", 500, "database is locked", "busy"),
            ("server_api", "CoordinationError", 400, "Choose an existing directory within this UI's workspace.", "validation"),
            ("server_api", "CoordinationError", 400, "Archived must be true or false.", "validation"),
            ("server_api", "ValueError", 400, "Expected a JSON object.", "validation"),
            ("server_api", "HTTP404", 404, "not found", "validation"),
            ("server_api", "ValidationError", 400, "The field is malformed.", "validation"),
            # A workspace that is not reachable is correctable input, not a defect of the application.
            ("server_api", "WorkspaceUnavailable", 400, "Workspace unavailable: a directory on an unmounted volume.", "validation"),
            ("server_api", "CoordinationError", 400, ROLLOUT_MISSING + THREAD, "defect"),
            ("server_api", "CoordinationError", 400, "Codex did not respond to thread/resume; refresh before retrying.", "defect"),
            ("server_api", "CoordinationError", 400, f"Session {THREAD} is not registered.", "defect"),
            ("server_api", "OSError", 400, "[Errno 28] No space left on device", "defect"),
            ("server_api", "SubmissionUncertainError", 409, "Acceptance unknown", "defect"),
            ("server_api", "RuntimeError", 500, "Unexpected state", "defect"),
            ("client_exception", "TypeError", None, "Cannot read properties of undefined (reading 'turns')", "defect"),
            ("client_exception", "TypeError", None, "Failed to fetch", "busy"),
            ("client_toast", "TypeError", None, "Load failed", "busy"),
            ("client_toast", "Error", None, "Could not refresh the workspace: the server returned an unreadable response. Try again shortly.", "busy"),
            ("client_toast", "Error", None, "Enter a message before sending.", "validation"),
            ("client_toast", "Error", 400, ROLLOUT_MISSING + THREAD, "defect"),
        ]
        for source, error_class, status, message, expected in cases:
            with self.subTest(message=message):
                self.assertEqual(alerts.classify(source, error_class, status, message, session), expected)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = CoordinationStore(Path(temporary.name) / "state.sqlite3")
        self.addCleanup(self.store.close_idle_connections)
        self.clock = Clock()
        self.ledger = alerts.UiErrorAlertLedger(self.store, clock=self.clock, write_interval=0)

    def report(self, thread=THREAD, message=None, **fields):
        accepted = self.ledger.report(**{
            "source": "server_api", "route": f"/api/browser/sessions/{thread}/messages", "http_method": "POST",
            "http_status": 400, "error_class": "CoordinationError", "message": message or ROLLOUT_MISSING + thread, **fields})
        self.assertTrue(self.ledger.flush())
        return accepted

    def test_schema_is_created_by_store_initialization_and_is_idempotent(self):
        with self.store._connection() as connection:
            columns = [row["name"] for row in connection.execute("PRAGMA table_info(ui_error_alerts)")]
            alerts.ensure_schema(connection)
        self.assertEqual(columns, [
            "fingerprint", "source", "severity", "route", "http_method", "http_status", "error_class",
            "sample_message", "sample_thread_id", "details_json", "occurrence_count", "first_seen_at",
            "last_seen_at", "triaged_at", "triaged_by", "resolution_note"])

    def test_repeated_alert_is_one_row_with_its_count_and_latest_sample(self):
        self.assertTrue(self.report())
        self.clock.now += 60
        self.assertTrue(self.report(thread=OTHER_THREAD, details={"code": "x", "ignored": ["list"], "stack": "s" * 9000}))
        listing = alerts.list_alerts(self.store)
        self.assertEqual((listing["matching"], listing["untriaged_defects"]), (1, 1))
        alert = listing["alerts"][0]
        self.assertEqual(alert["occurrence_count"], 2)
        self.assertEqual((alert["source"], alert["severity"], alert["http_method"], alert["http_status"]),
                         ("server_api", "defect", "POST", 400))
        self.assertEqual(alert["route"], "/api/browser/sessions/{id}/messages")
        self.assertEqual(alert["sample_thread_id"], OTHER_THREAD)
        self.assertEqual(alert["sample_message"], ROLLOUT_MISSING + OTHER_THREAD)
        self.assertEqual((alert["first_seen_at"], alert["last_seen_at"]), (1_000_000.0, 1_000_060.0))
        self.assertEqual(set(alert["details"]), {"code", "stack"})
        self.assertLessEqual(len(json.dumps(alert["details"])), alerts.DETAILS_LIMIT)
        self.assertTrue(alert["untriaged"])

    def test_occurrences_accepted_before_a_write_are_counted_in_one_row(self):
        entered, release = threading.Event(), threading.Event()
        original = self.ledger._write
        def write(batch):
            entered.set()
            release.wait(5)
            original(batch)
        with patch.object(self.ledger, "_write", side_effect=write):
            self.ledger.report(source="client_toast", route="/", error_class="Error", message="First failure")
            self.assertTrue(entered.wait(5))
            for _ in range(3):
                self.ledger.report(source="server_api", route="/api/browser/threads", http_status=400,
                                   error_class="CoordinationError", message="Provider unavailable.")
            release.set()
            self.assertTrue(self.ledger.flush())
        counts = {alert["sample_message"]: alert["occurrence_count"] for alert in alerts.list_alerts(self.store)["alerts"]}
        self.assertEqual(counts, {"First failure": 1, "Provider unavailable.": 3})

    def test_recurrence_after_acknowledgement_is_untriaged_again_and_keeps_its_reclassification(self):
        self.report(message="The conversation changed while it was being saved.")
        fingerprint = alerts.list_alerts(self.store, untriaged=True, severity="defect")["alerts"][0]["fingerprint"]
        self.clock.now += 10
        with self.assertRaisesRegex(CoordinationError, "Supply --note"):
            alerts.acknowledge(self.store, fingerprint, note=" ", clock=self.clock)
        with self.assertRaisesRegex(CoordinationError, "No interface error alert"):
            alerts.acknowledge(self.store, "abcdef", note="Absent", clock=self.clock)
        with self.assertRaisesRegex(CoordinationError, "at least 6 characters"):
            alerts.acknowledge(self.store, fingerprint[:3], note="Short", clock=self.clock)
        acknowledged = alerts.acknowledge(self.store, fingerprint[:8], note="Expected when two windows edit.",
                                          triaged_by="reviewer", severity="validation", clock=self.clock)
        self.assertEqual((acknowledged["triaged_at"], acknowledged["triaged_by"], acknowledged["resolution_note"],
                          acknowledged["severity"], acknowledged["untriaged"]),
                         (1_000_010.0, "reviewer", "Expected when two windows edit.", "validation", False))
        self.assertEqual(alerts.list_alerts(self.store, untriaged=True)["alerts"], [])
        self.clock.now += 10
        self.report(message="The conversation changed while it was being saved.")
        recurred = alerts.list_alerts(self.store, untriaged=True)["alerts"]
        self.assertEqual([(alert["fingerprint"], alert["severity"], alert["occurrence_count"]) for alert in recurred],
                         [(fingerprint, "validation", 2)])
        # The triage decision, not the classifier, decides whether it is a defect again.
        self.assertEqual(alerts.list_alerts(self.store)["untriaged_defects"], 0)

    def test_retention_removes_expired_then_triaged_then_least_recent_alerts(self):
        def messages():
            return sorted(alert["sample_message"] for alert in alerts.list_alerts(self.store, limit=3)["alerts"])
        with patch.object(alerts, "RETAINED_ROWS", 3):
            self.report(message="Expired failure")
            self.clock.now += alerts.RETAINED_SECONDS + 1
            for name in ("First", "Second", "Third"):
                self.clock.now += 1
                self.report(message=name + " failure")
            self.assertEqual(messages(), ["First failure", "Second failure", "Third failure"])
            newest = alerts.list_alerts(self.store, limit=3)["alerts"][0]
            alerts.acknowledge(self.store, newest["fingerprint"], note="Repaired.", clock=self.clock)
            self.clock.now += 1
            self.report(message="Fourth failure")
            self.assertEqual(messages(), ["First failure", "Fourth failure", "Second failure"])
            self.clock.now += 1
            self.report(message="Fifth failure")
            self.assertEqual(messages(), ["Fifth failure", "Fourth failure", "Second failure"])

    def test_recording_never_raises_and_is_bounded(self):
        self.assertFalse(self.ledger.report(source="unknown", route="/", error_class="Error", message="Bad source"))
        self.assertFalse(self.ledger.report(source="server_api", route="/", error_class="Error", message="  "))
        self.assertFalse(self.ledger.report(unexpected_field=True))
        with patch.object(self.store, "_connection", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertTrue(self.ledger.report(source="server_api", route="/", error_class="Error", message="Lost failure"))
            self.assertTrue(self.ledger.flush())
        self.assertEqual(alerts.list_alerts(self.store)["alerts"], [])
        # Admit all four distinct fingerprints before the writer can drain a batch.
        with patch.object(alerts, "MAXIMUM_PENDING_FINGERPRINTS", 2), self.ledger._condition:
            accepted = [self.ledger.report(source="server_api", route="/", error_class="Error", message=name + " failure")
                        for name in ("Alpha", "Beta", "Gamma", "Delta")]
        self.assertEqual(accepted, [True, True, False, False])
        self.assertTrue(self.ledger.flush())

    def test_close_writes_accepted_alerts_at_once_and_refuses_later_ones(self):
        ledger = alerts.UiErrorAlertLedger(self.store, clock=self.clock, write_interval=30)
        written = threading.Event()
        original = ledger._write
        def write(batch):
            original(batch)
            written.set()
        with patch.object(ledger, "_write", side_effect=write):
            self.assertTrue(ledger.report(source="server_api", route="/", error_class="Error", message="First failure"))
            self.assertTrue(written.wait(5))
            # The worker is inside its 30-second interval; a second alert waits for it.
            self.assertTrue(ledger.report(source="server_api", route="/", error_class="Error", message="Second failure"))
            self.assertFalse(ledger.flush(timeout=0.05))
            began = time.monotonic()
            ledger.close()
            self.assertLess(time.monotonic() - began, 5)
        self.assertIsNone(ledger._worker)
        self.assertEqual(sorted(alert["sample_message"] for alert in alerts.list_alerts(self.store)["alerts"]),
                         ["First failure", "Second failure"])
        self.assertFalse(ledger.report(source="server_api", route="/", error_class="Error", message="Late failure"))
        self.assertTrue(ledger.flush(timeout=0))
        self.assertEqual(len(alerts.list_alerts(self.store)["alerts"]), 2)

    def test_list_validates_its_filters(self):
        with self.assertRaisesRegex(CoordinationError, "Severity must be"):
            alerts.list_alerts(self.store, severity="fatal")
        with self.assertRaisesRegex(CoordinationError, "Limit must be"):
            alerts.list_alerts(self.store, limit=0)
        self.report()
        self.report(message="Choose a folder.")
        self.assertEqual([alert["severity"] for alert in alerts.list_alerts(self.store, severity="validation")["alerts"]],
                         ["validation"])
        self.assertEqual(len(alerts.list_alerts(self.store, limit=1)["alerts"]), 1)
        self.assertEqual(alerts.list_alerts(self.store, limit=1)["matching"], 2)


class AlertHTTPTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.server = make_ui_server(self.store, port=0, cwd=str(self.root), browser_sessions=self.sessions)
        self.ledger = self.server.RequestHandlerClass.error_alerts
        self.ledger.write_interval = 0
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop_server)
        self.url = "http://127.0.0.1:" + str(self.server.server_address[1])
        self.token = self.request("/api/browser/config")[1]["token"]

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(2)
        # Closing the server closed the ledger: nothing writes after shutdown.
        self.assertIsNone(self.ledger._worker)
        self.assertFalse(self.ledger.report(source="server_api", route="/", error_class="Error", message="Late failure"))
        self.store.close_idle_connections()

    def request(self, path, body=None, headers=None):
        request_headers = dict(headers or {})
        if body is not None:
            request_headers.setdefault("Content-Type", "application/json")
            request_headers.setdefault("X-Agent-Coord-Token", getattr(self, "token", ""))
        request = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None,
                                         headers=request_headers)
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, json.loads(response.read().decode()), response.headers.get("X-Agent-Coord-Alert-Recorded")

    def recorded(self, **filters):
        self.assertTrue(self.ledger.flush())
        query = "&".join(f"{key}={value}" for key, value in filters.items())
        status, listing, _ = self.request("/api/browser/diagnostics/errors" + ("?" + query if query else ""))
        self.assertEqual(status, 200)
        return listing

    def test_provider_failure_is_recorded_once_as_a_defect_and_marked_on_the_response(self):
        thread = self.sessions.create({})["session"]["thread_id"]
        for identity in (THREAD, OTHER_THREAD):
            with patch.object(self.sessions, "update", side_effect=CoordinationError(ROLLOUT_MISSING + identity)):
                status, result, marked = self.request("/api/browser/sessions/" + thread, {"archived": True})
            self.assertEqual((status, result, marked), (400, {"error": ROLLOUT_MISSING + identity}, "1"))
        listing = self.recorded(untriaged=1, severity="defect")
        self.assertEqual(listing["untriaged_defects"], 1)
        [alert] = listing["alerts"]
        self.assertEqual((alert["source"], alert["severity"], alert["error_class"], alert["occurrence_count"]),
                         ("server_api", "defect", "CoordinationError", 2))
        self.assertEqual((alert["route"], alert["http_method"], alert["http_status"], alert["sample_thread_id"]),
                         ("/api/browser/sessions/{id}", "POST", 400, thread))

    def test_stopped_kokoro_is_recorded_as_validation_on_a_fresh_database(self):
        with patch("agent_coord.speech.build_opener") as opener:
            opener.return_value.open.side_effect = ConnectionRefusedError()
            for route, body, prefix in (("voices", None, "Cannot load Kokoro voices."),
                                        ("audio", {"test": True}, "Cannot reach Kokoro.")):
                status, result, marked = self.request("/api/browser/speech/" + route, body)
                self.assertEqual((status, marked), (400, "1"))
                self.assertTrue(result["error"].startswith(prefix))
        listing = self.recorded()
        self.assertEqual(listing["untriaged_defects"], 0)
        self.assertEqual([alert["severity"] for alert in listing["alerts"]], ["validation", "validation"])
        self.assertEqual(alerts.classify("server_api", "CoordinationError", 400,
                                         "Kokoro returned an invalid voice list."), "defect")

    def test_contention_and_correctable_input_are_recorded_without_becoming_defects(self):
        thread = self.sessions.create({})["session"]["thread_id"]
        with patch.object(self.sessions, "update", side_effect=BrowserBusyError("Stop the running turn before archiving this session.")):
            self.assertEqual(self.request("/api/browser/sessions/" + thread, {"archived": True})[::2], (409, "1"))
        self.assertEqual(self.request("/api/browser/sessions/" + thread, {"archived": "yes"})[::2], (400, "1"))
        with patch.object(self.sessions, "list_work_threads", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(self.request("/api/browser/threads")[::2], (503, "1"))
        self.assertEqual(self.request("/api/browser/absent-route")[::2], (404, "1"))
        listing = self.recorded()
        self.assertEqual(sorted((alert["severity"], alert["http_status"]) for alert in listing["alerts"]),
                         [("busy", 409), ("busy", 503), ("validation", 400), ("validation", 404)])
        self.assertEqual(listing["untriaged_defects"], 0)

    def test_access_refusals_and_successes_are_not_recorded(self):
        thread = self.sessions.create({})["session"]["thread_id"]
        status, _, marked = self.request("/api/browser/sessions/" + thread, {"name": "Renamed"},
                                         headers={"X-Agent-Coord-Token": "stale"})
        self.assertEqual((status, marked), (403, None))
        status, _, marked = self.request("/api/browser/threads", headers={"Host": "attacker.example"})
        self.assertEqual((status, marked), (403, None))
        self.assertEqual(self.request("/api/browser/threads")[::2], (200, None))
        self.assertEqual(self.request("/not-an-api-route")[::2], (404, None))
        self.assertEqual(self.recorded()["alerts"], [])

    def test_interface_reports_are_recorded_and_validated(self):
        report = {"source": "client_exception", "message": "Cannot read properties of undefined (reading 'turns')",
                  "error_class": "TypeError", "route": "/", "thread_id": THREAD,
                  "details": {"file": "app.js", "line": 12, "column": 7, "stack": "TypeError: at render"}}
        self.assertEqual(self.request("/api/browser/diagnostics/errors", report), (202, {"recorded": True}, None))
        toast = {"source": "client_toast", "message": "Load failed", "error_class": "TypeError", "route": "/"}
        self.assertEqual(self.request("/api/browser/diagnostics/errors", toast)[:2], (202, {"recorded": True}))
        refusal = {**toast, "message": "Reload Ribbon Field before making changes.", "http_status": 403}
        self.assertEqual(self.request("/api/browser/diagnostics/errors", refusal)[:2], (202, {"recorded": False}))
        for invalid in ({**report, "source": "server_api"}, {**report, "message": ""}, {"source": "client_toast"}):
            status, _, marked = self.request("/api/browser/diagnostics/errors", invalid)
            # A refused report is never itself recorded as an alert.
            self.assertEqual((status, marked), (400, None))
        status, _, marked = self.request("/api/browser/diagnostics/errors", report, headers={"X-Agent-Coord-Token": "stale"})
        self.assertEqual((status, marked), (403, None))
        listing = self.recorded()
        self.assertEqual(sorted((alert["source"], alert["severity"], alert["occurrence_count"]) for alert in listing["alerts"]),
                         [("client_exception", "defect", 1), ("client_toast", "busy", 1)])
        exception = next(alert for alert in listing["alerts"] if alert["source"] == "client_exception")
        self.assertEqual((exception["sample_thread_id"], exception["details"]["line"]), (THREAD, 12))
        self.assertEqual(self.request("/api/browser/diagnostics/errors?severity=fatal")[::2], (400, None))
        self.assertEqual(self.request("/api/browser/diagnostics/errors?limit=many")[::2], (400, None))

    def test_unhandled_exception_is_recorded_with_its_cause(self):
        thread = self.sessions.create({})["session"]["thread_id"]
        with patch.object(self.sessions, "update", side_effect=RuntimeError("Unexpected state")), \
                patch.object(self.server, "handle_error"):
            with self.assertRaises((urllib.error.URLError, ConnectionError, OSError)):
                self.request("/api/browser/sessions/" + thread, {"name": "Renamed"})
        [alert] = self.recorded()["alerts"]
        self.assertEqual((alert["severity"], alert["error_class"], alert["http_status"], alert["sample_message"]),
                         ("defect", "RuntimeError", 500, "Unexpected state"))

    def test_a_failing_ledger_does_not_change_the_error_response(self):
        thread = self.sessions.create({})["session"]["thread_id"]
        with patch.object(self.ledger, "report", side_effect=RuntimeError("ledger unavailable")), \
                patch.object(self.sessions, "update", side_effect=CoordinationError("Provider unavailable.")):
            self.assertEqual(self.request("/api/browser/sessions/" + thread, {"archived": True}),
                             (400, {"error": "Provider unavailable."}, None))


class AlertCLITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = CoordinationStore(Path(temporary.name) / "state.sqlite3")
        self.addCleanup(self.store.close_idle_connections)
        ledger = alerts.UiErrorAlertLedger(self.store, write_interval=0)
        ledger.report(source="server_api", route=f"/api/browser/sessions/{THREAD}/messages", http_method="POST",
                      http_status=400, error_class="CoordinationError", message=ROLLOUT_MISSING + THREAD)
        ledger.report(source="server_api", route="/api/browser/projects", http_method="POST", http_status=400,
                      error_class="CoordinationError", message="Choose an existing directory.")
        self.assertTrue(ledger.flush())

    def run_command(self, *arguments, caller="triage-session"):
        with patch.dict("os.environ", {"AGENT_COORD_SESSION_ID": caller}):
            return cli_run(_parser().parse_args(["--db", str(self.store.database_path), "diagnostics", "errors", *arguments]),
                           store=self.store)

    def test_errors_lists_filters_and_acknowledges_as_json(self):
        listing = self.run_command()
        json.dumps(listing)
        self.assertEqual((listing["matching"], listing["untriaged_defects"]), (2, 1))
        defects = self.run_command("--untriaged", "--severity", "defect", "--limit", "5")["alerts"]
        self.assertEqual([alert["sample_thread_id"] for alert in defects], [THREAD])
        with self.assertRaisesRegex(CoordinationError, "Supply --note"):
            self.run_command("--ack", defects[0]["fingerprint"])
        with self.assertRaisesRegex(CoordinationError, "apply to --ack"):
            self.run_command("--note", "No alert named.")
        acknowledged = self.run_command("--ack", defects[0]["fingerprint"], "--note", "Repaired by archive reconciliation.")
        self.assertEqual((acknowledged["triaged_by"], acknowledged["resolution_note"], acknowledged["untriaged"]),
                         ("triage-session", "Repaired by archive reconciliation.", False))
        self.assertEqual(self.run_command("--untriaged", "--severity", "defect")["alerts"], [])
        validation = self.run_command("--severity", "validation")["alerts"][0]
        reclassified = self.run_command("--ack", validation["fingerprint"][:6], "--note", "A provider failure.",
                                        "--reclassify", "defect")
        self.assertEqual(reclassified["severity"], "defect")

    def test_listing_is_a_read_only_command_and_acknowledgement_is_not(self):
        from agent_coord.runtime_requests import _read_only_cli
        parse = lambda *arguments: _parser().parse_args(["diagnostics", "errors", *arguments])
        self.assertTrue(_read_only_cli(parse("--untriaged")))
        self.assertFalse(_read_only_cli(parse("--ack", "abcdef12", "--note", "Done.")))


if __name__ == "__main__":
    unittest.main()
