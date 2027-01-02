from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))
from agent_coord import provider_limits as limits
from agent_coord.desktop_runtime import AdmissionGate
from agent_coord.store import CoordinationStore, CoordinationError
from agent_coord.ui import LoopbackHTTPServer, _handler


class WindowTests(unittest.TestCase):
    def test_codex_multiple_buckets_duration_and_unknown_values(self):
        data = {"rateLimits": {"primary": {"usedPercent": 99}}, "rateLimitsByLimitId": {
            "codex": {"primary": {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": 1800000000},
                      "secondary": {"usedPercent": None, "windowDurationMins": 10080}},
            "review": {"limitName": "Reviews", "primary": {"usedPercent": 120, "windowDurationMins": 60}}}}
        rows = limits.codex_windows(data)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["used_percent"], 0)
        self.assertIn("5-hour", rows[0]["label"])
        self.assertIsNone(rows[1]["used_percent"])
        self.assertIn("Weekly", rows[1]["label"])
        self.assertEqual(rows[2]["used_percent"], 120)
        self.assertEqual(rows[2]["label"], "Reviews · 1-hour")

    def test_codex_legacy_and_invalid_counts(self):
        for value in (None, True, "42", -1, float("nan"), float("inf")):
            row = limits.codex_windows({"rateLimits": {"primary": {"usedPercent": value}}})[0]
            self.assertIsNone(row["used_percent"])
        self.assertEqual(limits.codex_windows({"rateLimits": {"primary": None}}), [])

    def test_claude_scoped_names_nulls_and_reset_times(self):
        data = {"five_hour": {"utilization": 25, "resets_at": "2026-10-26T18:00:00Z"},
                "seven_day": None, "seven_day_opus": {"utilization": 99}, "limits": [None,
                    {"kind": "session", "percent": 25},
                    {"kind": "weekly_scoped", "scope": None},
                    {"kind": "weekly_scoped", "percent": 0, "scope": {"model": {"display_name": "Fable"}}}]}
        rows = limits.claude_windows(data)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["label"], "Fable · Weekly")
        self.assertEqual(rows[1]["used_percent"], 0)
        self.assertIsInstance(rows[0]["resets_at"], float)
        self.assertIsNone(limits._timestamp("2026-10-26T18:00:00"))
        self.assertIsNone(limits._timestamp("not a time"))

    def test_antigravity_preserves_pools_and_deduplicates_buckets(self):
        rows = limits.antigravity_windows({"groups": [None, {"buckets": [
            {"bucketId": "gemini-5h", "remainingFraction": 1},
            {"bucketId": "3p-weekly", "remainingFraction": 0},
            {"bucketId": "gemini-5h", "remainingFraction": .2},
            {"bucketId": "new", "displayName": "New pool", "remainingFraction": 2},
            {"bucketId": "unknown"}]}]})
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]["used_percent"], 0)
        self.assertEqual(rows[1]["used_percent"], 100)
        self.assertIn("Claude and GPT", rows[1]["label"])
        self.assertIsNone(rows[2]["used_percent"])
        # proto3 omits a zero remaining fraction: a listed bucket without one is fully used.
        self.assertEqual(rows[3]["used_percent"], 100)
        with self.assertRaises(limits.QuotaError):
            limits.antigravity_windows({"unexpected": []})

    def test_antigravity_cli_output_reports_gemini_and_third_party_pools(self):
        payload = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.42, "reset_time": "2026-12-12T21:52:21Z"},
                {"id": "gemini-5h", "window": "5h", "reset_time": "2026-12-09T10:00:25Z"}]},
            {"name": "Claude and GPT models", "buckets": [
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
                {"id": "3p-5h", "window": "5h", "remaining_fraction": 1}]},
            {"name": "Future models", "buckets": [{"id": "future-5h", "window": "5h", "remaining_fraction": 0.75}]}]}}}
        rows = {row["id"]: row for row in limits.antigravity_windows(payload)}
        self.assertEqual(list(rows), ["gemini-weekly", "gemini-5h", "3p-weekly", "3p-5h", "future-5h"])
        self.assertEqual(rows["gemini-weekly"]["label"], "Gemini · Weekly")
        self.assertAlmostEqual(rows["gemini-weekly"]["used_percent"], 58)
        self.assertEqual(rows["gemini-5h"]["used_percent"], 100)
        self.assertEqual(rows["gemini-5h"]["label"], "Gemini · 5-hour")
        self.assertIsInstance(rows["gemini-5h"]["resets_at"], float)
        self.assertEqual(rows["3p-5h"]["used_percent"], 0)
        self.assertEqual(rows["future-5h"]["label"], "Future models · 5-hour")

    # `agy usage --json` groups recorded on 2027-01-01 after a mid-window refill:
    # more than a full weekly Gemini allowance, and a 5-hour Claude and GPT
    # limit the provider disabled while its weekly limit was exhausted.
    REFILL = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 1.0045195, "reset_time": "2027-01-02T21:52:21Z"},
            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h",
             "remaining_fraction": 0.9667298, "reset_time": "2027-01-02T04:15:18Z"}]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 0, "reset_time": "2027-01-06T19:09:16Z"},
            {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h",
             "disabled": True, "remaining_fraction": 0.8927053}]}]}}}

    @staticmethod
    def fraction(value, **bucket):
        rejected = []
        rows = limits.antigravity_windows({"groups": [{"buckets": [
            {"id": "gemini-weekly", "remaining_fraction": value, **bucket}]}]},
            lambda key, reason: rejected.append((key, reason)))
        return rows[0], rejected

    def test_antigravity_refill_above_a_full_allowance_is_full(self):
        rejected = []
        rows = {row["id"]: row for row in limits.antigravity_windows(
            self.REFILL, lambda *failure: rejected.append(failure))}
        self.assertEqual(rows["gemini-weekly"]["used_percent"], 0.0)
        self.assertEqual(rows["gemini-weekly"]["resets_at"], 1798926741.0)
        self.assertAlmostEqual(rows["gemini-5h"]["used_percent"], 3.327)
        self.assertEqual(rows["3p-weekly"]["used_percent"], 100)
        self.assertEqual(rejected, [])
        self.assertTrue(all("disabled" not in rows[key] for key in ("gemini-weekly", "gemini-5h", "3p-weekly")))

    def test_antigravity_fraction_boundaries(self):
        for value, used in ((0, 100), (0.25, 75), (1, 0), (1.0, 0), (1.0045195, 0), (1.05, 0)):
            row, rejected = self.fraction(value)
            self.assertEqual((row["used_percent"], rejected), (used, []), value)
        for value, reason in ((1.0501, "above_range"), (2.0, "above_range"), (2, "above_range"),
                              (-0.01, "negative"), ("bad", "non_numeric"), ("1", "non_numeric"),
                              (True, "non_numeric"), (float("nan"), "non_numeric"),
                              (float("inf"), "non_numeric"), ([1], "non_numeric")):
            row, rejected = self.fraction(value)
            self.assertIsNone(row["used_percent"], value)
            self.assertEqual(rejected, [("gemini-weekly", reason)], value)
        # An omitted fraction is proto3's zero, not a rejection.
        rows = limits.antigravity_windows({"groups": [{"buckets": [{"id": "gemini-5h"}]}]},
                                          lambda *failure: self.fail(failure))
        self.assertEqual(rows[0]["used_percent"], 100)
        # Without a recorder a rejected fraction is still unknown usage.
        self.assertIsNone(limits.antigravity_windows(
            {"groups": [{"buckets": [{"id": "gemini-5h", "remaining_fraction": -1}]}]})[0]["used_percent"])

    def test_antigravity_disabled_bucket_reports_no_usage(self):
        rejected = []
        rows = {row["id"]: row for row in limits.antigravity_windows(
            self.REFILL, lambda *failure: rejected.append(failure))}
        self.assertEqual(rows["3p-5h"], {"id": "3p-5h", "label": "Claude and GPT · 5-hour",
                                         "used_percent": None, "resets_at": None, "disabled": True})
        self.assertEqual(rejected, [])
        # A disabled bucket's fraction is not read, so it cannot be rejected either.
        row, rejected = self.fraction("bad", disabled=True)
        self.assertEqual((row["used_percent"], row["disabled"], rejected), (None, True, []))
        # Only the provider's boolean disables a bucket.
        for value in (False, None, "true", 1):
            row, _ = self.fraction(0.5, disabled=value)
            self.assertEqual(row["used_percent"], 50)
            self.assertNotIn("disabled", row)

    def test_muse_allowance_shapes(self):
        rows = limits.muse_windows({"tier": "power", "observedAtMs": 1, "window": {
            "usedPercent": 130, "windowDurationMins": 300, "resetsAtMs": 1800000000000},
            "weekly": {"usedPercent": 12, "resetsAtMs": 1800500000000}})
        self.assertEqual([(r["id"], r["label"], r["used_percent"], r["resets_at"]) for r in rows],
                         [("current", "Current · 5-hour", 130, 1800000000.0), ("weekly", "Weekly", 12, 1800500000.0)])
        # Recorded from Muse Code 1.4.28 `muse usage --json` after one turn.
        live = {"asOfMs": 1796793594981, "source": "mint", "tier": "Muse Code Power Usage",
                "weekly": {"resetsAtMs": 1797206400000, "usedPercent": 10},
                "window": {"resetsAtMs": 1796811572000, "usedPercent": 0}}
        self.assertEqual([(r["id"], r["label"], r["used_percent"], r["resets_at"]) for r in limits.muse_windows(live)],
                         [("current", "Current", 0, 1796811572.0), ("weekly", "Weekly", 10, 1797206400.0)])
        snake = limits.muse_windows({"window": {"used_percent": 5, "window_duration_mins": 300,
                                                "resets_at": "2026-12-09T10:00:00Z"}})
        self.assertEqual(snake[0]["used_percent"], 5)
        self.assertIsInstance(snake[0]["resets_at"], float)
        with self.assertRaises(limits.QuotaError):
            limits.muse_windows({"tier": "power"})


class AntigravityCreditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = SimpleNamespace(database_path=Path(directory.name, "state.sqlite3"))
        self.path = limits.provider_directory(self.store) / "credit-balance.json"

    def export(self, value, *, command="credits", status="SUCCESS"):
        payload = {"status": status, "command": {"name": command, "data": {"remaining_credits": value}},
                   "session_id": "private-session"}
        return io.BytesIO(json.dumps(payload).encode())

    def test_last_recorded_balance_is_independent_of_quota_refresh(self):
        collector = Mock(return_value={"account": limits.AGY_ACCOUNT, "windows": [{"id": "gemini-weekly"}]})
        service = limits.ProviderLimits(SimpleNamespace(store=self.store), clock=lambda: 1000,
                                        collectors={"antigravity": collector})
        def refresh():
            rows = service.refresh("antigravity")["providers"]
            self.assertTrue(all("credits" not in row for row in rows if row["provider"] != "antigravity"))
            return next(row for row in rows if row["provider"] == "antigravity")

        self.assertIsNone(refresh()["credits"])
        with patch.object(limits.time, "time", return_value=900):
            limits.record_antigravity_credits(self.store, self.export(0))
        row = refresh()
        self.assertEqual(row["observed_at"], 1000)
        self.assertEqual(row["credits"], {"remaining": 0, "recorded_at": 900})
        self.assertEqual(json.loads(self.path.read_bytes()), row["credits"])
        collector.assert_called_once()
        service.clock = lambda: 1200
        collector.return_value["account"] = "standalone sign-in"
        self.assertNotIn("credits", refresh())

    def test_rejected_exports_preserve_previous_reading(self):
        limits.record_antigravity_credits(self.store, self.export(100))
        original = self.path.read_bytes()
        invalid = [self.export(value) for value in [None, True, "0", -1, 0.5, 2**53]]
        invalid += [self.export(0, command="usage"), self.export(0, status="ERROR"),
                    io.BytesIO(b"{}"), io.BytesIO(b"x" * (limits.MAX_BYTES + 1))]
        for stream in invalid:
            with self.assertRaises(CoordinationError):
                limits.record_antigravity_credits(self.store, stream)
        self.assertEqual(self.path.read_bytes(), original)
        self.path.write_bytes(original.ljust(1024) + b"x")
        self.assertIsNone(limits._recorded_antigravity_credits(self.store))


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000
        self.read = Mock(return_value={"windows": [{"id": "five_hour", "used_percent": 35}], "plan": "Pro"})
        self.service = limits.ProviderLimits(None, clock=lambda: self.now, collectors={"claude": self.read})

    def row(self):
        return next(p for p in self.service.snapshot()["providers"] if p["provider"] == "claude")

    def test_cache_is_lazy_coalesces_tabs_and_returns_copies(self):
        self.assertEqual(self.row()["state"], "not_loaded")
        self.read.assert_not_called()
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.service.refresh, ["claude"] * 8))
        self.read.assert_called_once()
        self.assertEqual(self.row()["state"], "ready")
        self.row()["windows"].clear()
        self.assertEqual(len(self.row()["windows"]), 1)
        self.now += 120
        self.assertTrue(self.row()["stale"])
        self.service.refresh("claude")
        self.assertEqual(self.read.call_count, 2)

    def test_failed_refresh_preserves_reading_but_never_raw_errors(self):
        self.service.refresh("claude")
        self.now += 121
        self.read.side_effect = RuntimeError("secret-token full upstream response")
        self.service.refresh("claude")
        row = self.row()
        self.assertEqual(row["state"], "error")
        self.assertTrue(row["stale"])
        self.assertEqual(row["observed_at"], 1000)
        self.assertEqual(row["windows"][0]["used_percent"], 35)
        self.assertNotIn("secret-token", json.dumps(self.service.snapshot()))
        self.service.refresh("claude")
        self.assertEqual(self.read.call_count, 2)

    def test_auth_failure_and_account_switch_clear_previous_usage(self):
        self.service._identity("claude", "account-one")
        self.service.refresh("claude")
        self.service._identity("claude", "account-two")
        self.assertEqual(self.row()["windows"], [])
        self.now += 121
        self.service.refresh("claude")
        self.now += 121
        self.read.side_effect = limits.QuotaError("Sign in again", state="sign_in_required")
        self.service.refresh("claude")
        self.assertEqual(self.row()["windows"], [])
        self.assertIsNone(self.row()["observed_at"])

    def test_empty_payload_is_unavailable_and_retry_after_is_respected(self):
        self.read.return_value = {"windows": []}
        self.service.refresh("claude")
        self.assertEqual(self.row()["state"], "unavailable")
        self.now += 61
        self.read.side_effect = limits.QuotaError("Wait", retry_after=600)
        self.service.refresh("claude")
        self.assertEqual(self.row()["next_refresh_at"], self.now + 600)
        with self.assertRaises(CoordinationError):
            self.service.refresh(["claude"])


class CollectorTests(unittest.TestCase):
    def test_claude_file_credentials_match_runtime_ignoring_inherited_api_key(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "file-token"}}))
            with patch.dict(limits.os.environ, {"CLAUDE_CONFIG_DIR": directory, "ANTHROPIC_API_KEY": "inherited"}, clear=True):
                self.assertEqual(limits._claude_credential()["accessToken"], "file-token")
            with patch.dict(limits.os.environ, {"ANTHROPIC_BASE_URL": "https://example.com"}, clear=True):
                with self.assertRaises(limits.QuotaError) as error:
                    limits._claude_credential()
                self.assertEqual(error.exception.state, "unsupported")

    def test_codex_reads_account_and_limits_without_starting_a_thread(self):
        rpc = Mock()
        rpc.request.side_effect = [{"account": {"type": "chatgpt", "email": "test@example.com", "planType": "pro"}},
                                  {"rateLimits": {"primary": {"usedPercent": 12}}}]
        service = limits.ProviderLimits(SimpleNamespace(rpc=rpc))
        row = service.refresh("codex")["providers"][0]
        self.assertEqual(row["state"], "ready")
        self.assertEqual([c.args[0] for c in rpc.request.call_args_list], ["account/read", "account/rateLimits/read"])
        self.assertEqual(row["account"], "test@example.com")

    def test_claude_uses_current_access_token_without_rotating_credentials(self):
        service = limits.ProviderLimits(None)
        with patch.object(limits, "_claude_credential", return_value={"accessToken": "private", "refreshToken": "refresh", "subscriptionType": "max"}), \
             patch.object(limits, "_http_json", return_value={"five_hour": {"utilization": 0}}) as http:
            result = service.refresh("claude")
        self.assertEqual(http.call_count, 1)
        self.assertEqual(http.call_args.args[0], "https://api.anthropic.com/api/oauth/usage")
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("refreshToken", json.dumps(result))

    def test_antigravity_uses_profile_project_and_keeps_access_only_in_memory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "profile/antigravity-acp/acp_token.json"
            path.parent.mkdir(parents=True)
            original = json.dumps({"client_id": "id", "client_secret": "private", "refresh_token": "refresh", "project_id": "project"})
            path.write_text(original)
            service = limits.ProviderLimits(SimpleNamespace(store=None))
            quota = {"groups": [{"buckets": [{"bucketId": "3p-5h", "remainingFraction": .5}]}]}
            with patch.object(limits, "provider_directory", return_value=root), patch.object(limits, "_http_json", side_effect=[
                {"access_token": "private-access", "expires_in": 3600}, quota, quota]) as http:
                first = service._antigravity()
                service._antigravity()
            self.assertEqual(http.call_count, 3)
            self.assertEqual(http.call_args_list[1].kwargs["body"], {"project": "project"})
            self.assertEqual(path.read_text(), original)
            self.assertEqual(first["windows"][0]["used_percent"], 50)
            self.assertNotIn("private", json.dumps(first))

    def test_antigravity_reads_agy_cli_when_sessions_use_it(self):
        runtime = SimpleNamespace(kind="cli", binary=Path("/bin/agy"))
        payload = {"status": "SUCCESS", "command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
            {"id": "gemini-5h", "remaining_fraction": 0.5}]}]}}}
        service = limits.ProviderLimits(SimpleNamespace(store=object()))
        with patch.object(limits, "antigravity_runtime", return_value=runtime), \
             patch.object(limits, "_run_json", return_value=(0, payload, "")) as run, \
             patch.object(limits, "_http_json") as http:
            result = service._antigravity()
        http.assert_not_called()
        self.assertEqual(run.call_args.args[0], ["/bin/agy", "usage", "--json"])
        self.assertEqual(result["windows"][0]["label"], "Gemini · 5-hour")
        with patch.object(limits, "antigravity_runtime", return_value=runtime), \
             patch.object(limits, "_run_json", return_value=(1, None, "error: not signed in")):
            with self.assertRaises(limits.QuotaError) as error:
                service._antigravity()
        self.assertEqual(error.exception.state, "sign_in_required")

    def test_rejected_antigravity_fractions_are_recorded_without_content(self):
        runtime = SimpleNamespace(kind="cli", binary=Path("/bin/agy"))
        secret = "private-bucket-name"
        payload = {"status": "SUCCESS", "account": "private@example.com", "command": {"data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "gemini-weekly", "remaining_fraction": 1.0501},
                {"id": "gemini-5h", "remaining_fraction": -0.01},
                {"id": "3p-weekly", "remaining_fraction": 1.0045195},
                {"id": "3p-5h", "remaining_fraction": "bad", "disabled": True},
                {"id": secret, "remaining_fraction": "bad"}]}]}}}
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / ".state.sqlite3"
            path = Path(directory) / ".state.provider-limits-failures.jsonl"
            now = [1798848944.0]
            service = limits.ProviderLimits(SimpleNamespace(store=SimpleNamespace(database_path=database)),
                                            clock=lambda: now[0])
            with patch.object(limits, "antigravity_runtime", return_value=runtime), \
                 patch.object(limits, "_run_json", return_value=(0, payload, "")):
                windows = {row["id"]: row["used_percent"] for row in service._antigravity()["windows"]}
                self.assertEqual(windows, {"gemini-weekly": None, "gemini-5h": None, "3p-weekly": 0,
                                           "3p-5h": None, secret: None})
                text = path.read_text()
                rows = [json.loads(line) for line in text.splitlines()]
                self.assertEqual([(row["bucket"], row["reason"]) for row in rows[:2]],
                                 [("gemini-weekly", "above_range"), ("gemini-5h", "negative")])
                self.assertEqual(rows[2]["reason"], "non_numeric")
                self.assertRegex(rows[2]["bucket"], r"^sha256:[0-9a-f]{12}$")
                self.assertEqual(len(rows), 3)
                for row in rows:
                    self.assertEqual(set(row), {"at", "surface", "operation", "provider", "bucket", "reason"})
                    self.assertEqual(datetime.fromisoformat(row["at"]).timestamp(), now[0])
                for private in (secret, "private@example.com", "1.0501", "0.01", "bad"):
                    self.assertNotIn(private, text)
                # The same rejection within the hour is one row; afterwards it is recorded again.
                now[0] += limits.FRACTION_FAILURE_INTERVAL - 1
                service._antigravity()
                self.assertEqual(path.read_text(), text)
                now[0] += 1
                service._antigravity()
                self.assertEqual(len(path.read_text().splitlines()), 6)
            self.assertEqual(sorted(item.name for item in Path(directory).iterdir()), [path.name])

    def test_rejected_fraction_log_is_bounded_and_never_blocks_a_reading(self):
        with tempfile.TemporaryDirectory() as directory:
            now = [0.0]
            log = limits.RejectedFractionLog(Path(directory) / ".state.sqlite3", clock=lambda: now[0])
            with patch.object(limits, "FRACTION_FAILURE_BYTES", 400):
                for _ in range(40):
                    now[0] += limits.FRACTION_FAILURE_INTERVAL
                    log.record("gemini-weekly", "above_range")
            files = sorted(Path(directory).iterdir())
            self.assertEqual([item.name for item in files], [log.path.name, log.path.name + ".1"])
            self.assertTrue(all(item.stat().st_size < 600 for item in files))
            missing = limits.RejectedFractionLog(Path(directory) / "absent/.state.sqlite3")
            missing.record("gemini-weekly", "negative")
            self.assertFalse(missing.path.parent.exists())
        # A session without a coordination database has nowhere durable to write.
        self.assertIsNone(limits.ProviderLimits(SimpleNamespace(store=None)).rejected_fraction)
        self.assertIsNone(limits.ProviderLimits(SimpleNamespace(store=object())).rejected_fraction)

    def test_run_json_blocks_browser_openers_and_ignores_banner_text(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "provider"
            script.write_text("#!/bin/sh\nopen https://example.invalid >/dev/null 2>&1 && echo opened\n"
                              "echo 'banner'; echo '{\"status\": \"SUCCESS\"}'\n")
            script.chmod(0o700)
            code, payload, text = limits._run_json([str(script)], env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(code, 0)
        self.assertEqual(payload, {"status": "SUCCESS"})
        self.assertNotIn("opened", text)

    def test_muse_collector_states(self):
        clock = SimpleNamespace(now=1000)
        service = limits.ProviderLimits(SimpleNamespace(store=object()), clock=lambda: clock.now)
        populated = {"allowance": {"tier": "power", "window": {"usedPercent": 20, "windowDurationMins": 300,
                     "resetsAtMs": 1_000_000}, "weekly": {"usedPercent": 40, "resetsAtMs": 900_000_000}}}
        empty = {"allowance": None, "reason": "server_sent_no_usage", "schemaVersion": 1}

        def refresh(payload, text="", code=0):
            clock.now += limits.REFRESH_SECONDS
            with patch.object(limits, "muse_runtime", return_value="/bin/muse"), \
                 patch.object(limits, "_run_json", return_value=(code, payload, text)) as run:
                row = service.refresh("muse")["providers"][4]
            self.assertEqual(run.call_args.args[0], ["/bin/muse", "usage", "--json"])
            self.assertEqual(run.call_args.kwargs["env"]["MUSE_NO_AUTO_UPDATE"], "1")
            return row

        row = refresh(empty)
        self.assertEqual((row["state"], row["message"], row["windows"]), ("unavailable", limits.MUSE_NO_USAGE, []))
        row = refresh(populated)
        self.assertEqual(row["state"], "ready")
        self.assertEqual(row["plan"], "power")
        self.assertEqual([w["used_percent"] for w in row["windows"]], [20, 40])
        # After the 5-hour window resets, Muse sends no usage; the unexpired weekly block remains true.
        row = refresh(empty)
        self.assertEqual(row["state"], "ready")
        self.assertEqual(row["message"], limits.MUSE_NO_USAGE)
        self.assertEqual([w["id"] for w in row["windows"]], ["weekly"])
        row = refresh(None, "error: not logged in: run `muse login` first", 1)
        self.assertEqual(row["state"], "sign_in_required")
        row = refresh({"allowance": None, "reason": "api_key"})
        self.assertEqual(row["state"], "unsupported")
        with patch.object(limits, "muse_runtime", side_effect=CoordinationError("missing")):
            clock.now += limits.REFRESH_SECONDS
            row = service.refresh("muse")["providers"][4]
        self.assertEqual(row["state"], "unavailable")

    def test_claude_expired_credentials_do_not_make_network_requests(self):
        service = limits.ProviderLimits(None, clock=lambda: 100)
        with patch.object(limits, "_claude_credential", return_value={"accessToken": "private", "expiresAt": 99000}), \
             patch.object(limits, "_http_json") as http:
            result = service.refresh("claude")
        http.assert_not_called()
        self.assertEqual(result["providers"][1]["state"], "sign_in_required")

    def test_claude_keychain_queries_current_user_and_ignores_mcpoauth_only_entries(self):
        from agent_coord import context

        calls = []

        def fake_security(cmd, **_kwargs):
            calls.append(cmd)
            if "-a" in cmd:
                account = cmd[cmd.index("-a") + 1]
                if account == "walle":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps({"claudeAiOauth": {"accessToken": "real-token", "subscriptionType": "max"}}),
                    )
                return SimpleNamespace(returncode=44, stdout="")
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"mcpOAuth": {"server": {"accessToken": "mcp-only"}}}),
            )

        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(limits.os.environ, {}, clear=True), \
             patch.object(limits.Path, "home", return_value=Path(directory)), \
             patch.object(limits.sys, "platform", "darwin"), \
             patch.object(context, "current_username", return_value="walle"), \
             patch.object(limits.subprocess, "run", side_effect=fake_security):
            cred = limits._claude_credential()
        self.assertEqual(cred["accessToken"], "real-token")
        self.assertEqual(calls, [["security", "find-generic-password", "-s", "Claude Code-credentials", "-a", "walle", "-w"]])

    def test_claude_keychain_rejects_mcpoauth_only_fallback_as_sign_in_required(self):
        from agent_coord import context

        calls = []

        def fake_security(cmd, **_kwargs):
            calls.append(cmd)
            if "-a" in cmd:
                return SimpleNamespace(returncode=44, stdout="")
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({"mcpOAuth": {"server": {"accessToken": "mcp-only"}}}),
            )

        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(limits.os.environ, {}, clear=True), \
             patch.object(limits.Path, "home", return_value=Path(directory)), \
             patch.object(limits.sys, "platform", "darwin"), \
             patch.object(context, "current_username", return_value="walle"), \
             patch.object(limits.subprocess, "run", side_effect=fake_security):
            with self.assertRaises(limits.QuotaError) as raised:
                limits._claude_credential()
        self.assertEqual(raised.exception.state, "sign_in_required")
        self.assertEqual(len(calls), 2)
        self.assertIn("-a", calls[0])
        self.assertNotIn("-a", calls[1])

    def test_spawn_environment_normalizes_missing_user_and_root_logname_for_non_root_uid(self):
        from agent_coord import context, desktop_runtime, jobs

        fake_pw = SimpleNamespace(pw_name="walle")
        with patch.object(context.os, "getuid", return_value=501), \
             patch.object(context.pwd, "getpwuid", return_value=fake_pw):
            normalized = context.normalize_user_environment({"LOGNAME": "root", "PATH": "/usr/bin"})
            self.assertEqual(normalized["USER"], "walle")
            self.assertEqual(normalized["LOGNAME"], "walle")

            preserved = context.normalize_user_environment({"USER": "custom", "LOGNAME": "custom"})
            self.assertEqual(preserved["USER"], "custom")
            self.assertEqual(preserved["LOGNAME"], "custom")

            with patch.dict(context.os.environ, {"LOGNAME": "root", "PATH": "/usr/bin"}, clear=True):
                claude_env = context.client_environment(
                    context.os.environ, Path("/tmp/state.sqlite3"), "claude", session_id="session-1"
                )
                self.assertEqual(claude_env["USER"], "walle")
                self.assertEqual(claude_env["LOGNAME"], "walle")
                payload_env = desktop_runtime.payload_environment(Path("/tmp/payload"))
                self.assertEqual(payload_env["USER"], "walle")
                self.assertEqual(payload_env["LOGNAME"], "walle")
                sup_env = jobs.supervisor_environment()
                self.assertEqual(sup_env["USER"], "walle")
                self.assertEqual(sup_env["LOGNAME"], "walle")

        with patch.object(context.os, "getuid", return_value=0), \
             patch.object(context.pwd, "getpwuid", return_value=SimpleNamespace(pw_name="root")):
            root_env = context.normalize_user_environment({"LOGNAME": "root"})
            self.assertEqual(root_env["USER"], "root")
            self.assertEqual(root_env["LOGNAME"], "root")


class MuseRetentionTests(unittest.TestCase):
    """The last observed Muse windows survive a runtime restart and never outlive their reset."""
    POPULATED = {"allowance": {"tier": "power", "window": {"usedPercent": 20, "windowDurationMins": 300,
                 "resetsAtMs": 5_000_000}, "weekly": {"usedPercent": 40, "resetsAtMs": 900_000_000}}}
    EMPTY = {"allowance": None, "reason": "server_sent_no_usage", "schemaVersion": 1}

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = Path(self.directory.name) / "state.sqlite3"
        self.state = Path(self.directory.name) / ".state.sqlite3.provider-limits"
        self.record, self.failures = self.state / "muse_windows.json", self.state / "failures.json"
        self.clock = SimpleNamespace(now=1000)

    def runtime(self):
        """A new runtime process: empty memory, same coordination database."""
        return limits.ProviderLimits(SimpleNamespace(store=SimpleNamespace(database_path=self.database)),
                                     clock=lambda: self.clock.now)

    def refresh(self, service, payload, text="", code=0):
        with patch.object(limits, "muse_runtime", return_value="/bin/muse"), \
             patch.object(limits, "_run_json", return_value=(code, payload, text)):
            return service.refresh("muse")["providers"][4]

    def test_live_reading_is_saved_outside_memory(self):
        row = self.refresh(self.runtime(), self.POPULATED)
        self.assertEqual(row["state"], "ready")
        saved = json.loads(self.record.read_text())
        self.assertEqual((saved["version"], saved["observed_at"]), (1, 1000))
        self.assertEqual([(w["id"], w["used_percent"], w["resets_at"]) for w in saved["windows"]],
                         [("current", 20, 5000.0), ("weekly", 40, 900000.0)])
        self.assertEqual(self.record.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(path.name for path in self.state.iterdir()), ["muse_windows.json"])

    def test_restart_without_usage_reloads_unexpired_windows(self):
        self.refresh(self.runtime(), self.POPULATED)
        self.clock.now = 2000
        row = self.refresh(self.runtime(), self.EMPTY)
        self.assertEqual((row["state"], row["message"], row["stale"]), ("ready", limits.MUSE_NO_USAGE, False))
        self.assertEqual(row["observed_at"], 2000)
        self.assertEqual([(w["id"], w["label"], w["used_percent"], w["resets_at"]) for w in row["windows"]],
                         [("current", "Current · 5-hour", 20, 5000.0), ("weekly", "Weekly", 40, 900000.0)])
        self.assertFalse(self.failures.exists())

    def test_expired_windows_are_never_served(self):
        self.refresh(self.runtime(), self.POPULATED)
        self.clock.now = 5000  # the moment the current window resets
        row = self.refresh(self.runtime(), self.EMPTY)
        self.assertEqual(row["state"], "ready")
        self.assertEqual([w["id"] for w in row["windows"]], ["weekly"])
        self.clock.now = 900_000  # both windows have reset; nothing known is still true
        for service in (self.runtime(), self.runtime()):
            row = self.refresh(service, self.EMPTY)
            self.assertEqual((row["state"], row["message"], row["windows"], row["observed_at"]),
                             ("unavailable", limits.MUSE_NO_USAGE, [], None))
        self.assertFalse(self.failures.exists())

    def test_newer_live_reading_replaces_the_record(self):
        service = self.runtime()
        self.refresh(service, self.POPULATED)
        self.clock.now = 2000
        newer = {"allowance": {"window": {"usedPercent": 61, "resetsAtMs": 9_000_000},
                               "weekly": {"usedPercent": 140, "resetsAtMs": 900_000_000}}}
        self.refresh(service, newer)
        self.clock.now = 3000
        row = self.refresh(self.runtime(), self.EMPTY)
        self.assertEqual([(w["id"], w["used_percent"]) for w in row["windows"]], [("current", 61), ("weekly", 140)])

    def test_corrupt_records_fail_safe_and_are_counted(self):
        self.state.mkdir()
        valid = {"version": 1, "observed_at": 900, "windows": [
            {"id": "weekly", "label": "Weekly", "used_percent": 40, "resets_at": 900000}]}
        corrupt = [b"{not json", b"[]", b"\xff\xfe", b"x" * (limits.MUSE_RETENTION_BYTES + 1),
                   json.dumps({**valid, "version": 2}).encode(),
                   json.dumps({**valid, "observed_at": 99999}).encode(),  # dated after this moment
                   json.dumps({**valid, "windows": "weekly"}).encode(),
                   json.dumps({**valid, "windows": [{**valid["windows"][0], "resets_at": "soon"}]}).encode(),
                   json.dumps({**valid, "windows": [{**valid["windows"][0], "used_percent": -5}]}).encode(),
                   json.dumps({**valid, "windows": [{**valid["windows"][0], "id": "codex"}]}).encode(),
                   json.dumps({**valid, "windows": valid["windows"] * 2}).encode(),
                   b'{"version": 1, "observed_at": 900, "windows": [{"id": "weekly", "label": "Weekly", '
                   b'"used_percent": NaN, "resets_at": Infinity}]}']
        for count, raw in enumerate(corrupt, 1):
            self.record.write_bytes(raw)
            row = self.refresh(self.runtime(), self.EMPTY)
            self.clock.now += limits.REFRESH_SECONDS
            self.assertEqual((row["state"], row["message"], row["windows"]),
                             ("unavailable", limits.MUSE_NO_USAGE, []), raw[:40])
            ledger = json.loads(self.failures.read_text())
            self.assertEqual(list(ledger), ["record_invalid"])
            self.assertEqual((ledger["record_invalid"]["count"], ledger["record_invalid"]["operation"]),
                             (count, "muse_windows"))
        self.assertEqual(ledger["record_invalid"]["first"], 1000)
        # The control: the same shape without a defect is served.
        self.record.write_text(json.dumps(valid))
        self.assertEqual(self.refresh(self.runtime(), self.EMPTY)["state"], "ready")
        # A live reading repairs a corrupt record.
        self.record.write_bytes(b"{not json")
        self.clock.now += limits.REFRESH_SECONDS
        self.refresh(self.runtime(), self.POPULATED)
        self.assertEqual(json.loads(self.record.read_text())["version"], 1)

    def test_unreadable_and_unwritable_storage_never_break_the_reading(self):
        self.state.mkdir()
        self.record.mkdir()  # neither readable as a record nor replaceable by one
        row = self.refresh(self.runtime(), self.EMPTY)
        self.assertEqual(row["state"], "unavailable")
        self.clock.now += limits.REFRESH_SECONDS
        row = self.refresh(self.runtime(), self.POPULATED)
        self.assertEqual((row["state"], [w["used_percent"] for w in row["windows"]]), ("ready", [20, 40]))
        ledger = json.loads(self.failures.read_text())
        self.assertEqual({code: value["count"] for code, value in ledger.items()},
                         {"record_unreadable": 1, "write_failed": 1})
        # Even the failure ledger being unusable is not an error.
        self.failures.unlink()
        self.failures.mkdir()
        self.clock.now += limits.REFRESH_SECONDS
        self.assertEqual(self.refresh(self.runtime(), self.POPULATED)["state"], "ready")

    def test_changed_sign_in_discards_the_record(self):
        for payload, text, code, state in ((None, "error: not logged in: run `muse login` first", 1, "sign_in_required"),
                                           ({"allowance": None, "reason": "api_key"}, "", 0, "unsupported"),
                                           ({"allowance": None, "reason": "no_allowance"}, "", 0, "unavailable")):
            service = self.runtime()
            self.refresh(service, self.POPULATED)
            self.assertTrue(self.record.exists())
            self.clock.now += limits.REFRESH_SECONDS
            self.assertEqual(self.refresh(service, payload, text, code)["state"], state)
            self.assertFalse(self.record.exists())
            self.clock.now += limits.REFRESH_SECONDS
            for candidate in (service, self.runtime()):
                self.assertEqual(self.refresh(candidate, self.EMPTY)["state"], "unavailable")
                self.clock.now += limits.REFRESH_SECONDS
        # A transient failure is not a changed sign-in: the record stays.
        service = self.runtime()
        self.refresh(service, self.POPULATED)
        self.clock.now += limits.REFRESH_SECONDS
        self.assertEqual(self.refresh(service, None, "connection reset", 1)["state"], "error")
        self.assertTrue(self.record.exists())

    def test_runtime_without_a_database_keeps_memory_only(self):
        for sessions in (None, SimpleNamespace(store=object())):
            service = limits.ProviderLimits(sessions, clock=lambda: self.clock.now)
            self.assertIsNone(service.muse_record)
        self.assertFalse(self.state.exists())

    def test_reloaded_packet_carries_what_a_capacity_reader_requires(self):
        self.refresh(self.runtime(), self.POPULATED)
        self.clock.now = 2000
        row = self.refresh(self.runtime(), self.EMPTY)
        json.dumps(row, allow_nan=False)
        self.assertEqual((row["provider"], row["state"], row["stale"], row["checked_at"]), ("muse", "ready", False, 2000))
        for window in row["windows"]:
            self.assertIn(window["id"], ("current", "weekly"))
            self.assertGreater(window["resets_at"], self.clock.now)
            self.assertTrue(0 <= window["used_percent"] <= 100)


class UsageHTTPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = CoordinationStore(Path(temp.name) / "state.sqlite3")
        self.sessions = SimpleNamespace(store=self.store, cwd=temp.name, admission=AdmissionGate())
        self.collect = Mock(return_value={"windows": [{"id": "5h", "label": "5-hour", "used_percent": 20, "resets_at": None}]})
        self.limits = limits.ProviderLimits(self.sessions, collectors={"claude": self.collect})
        with patch("agent_coord.ui.ProviderLimits", return_value=self.limits):
            # This server class closes the handler's alert ledger with the server. Refused requests
            # are recorded by a background writer, which must finish before the directory is removed.
            self.server = LoopbackHTTPServer(("127.0.0.1", 0), _handler(self.store, None, None, self.sessions, "test-csrf"))
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(2)

    def request(self, path, body=None, headers=None):
        headers = {"Content-Type": "application/json", "X-Agent-Coord-Token": "test-csrf", **(headers or {})}
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode() if body is not None else None, headers=headers)
        try:
            response = urllib.request.urlopen(req, timeout=2)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, response.headers, response.read().decode()

    def test_page_assets_and_framing(self):
        for path in ("/usage", "/provider-usage.js", "/provider-usage.css"):
            code, _, body = self.request(path)
            self.assertEqual(code, 200)
            self.assertTrue(body)
        self.assertEqual(self.request("/usage")[1]["X-Frame-Options"], "DENY")
        self.assertEqual(self.request("/usage?embedded=1")[1]["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(self.request("/usage?embedded=1", headers={"Host": "attacker.example"})[0], 403)

    def test_snapshot_is_passive_refresh_requires_csrf_and_known_provider(self):
        self.assertEqual(self.request("/api/browser/provider-usage")[0], 200)
        self.collect.assert_not_called()
        path = "/api/browser/provider-usage/refresh"
        self.assertEqual(self.request(path, {"provider": "claude"}, {"X-Agent-Coord-Token": ""})[0], 403)
        self.collect.assert_not_called()
        self.assertEqual(self.request(path, {"provider": "bad"})[0], 400)
        self.assertEqual(self.request(path, {"provider": "claude", "url": "https://evil.test"})[0], 400)
        code, _, body = self.request(path, {"provider": "claude"})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["providers"][1]["state"], "ready")
        self.collect.assert_called_once()

    def test_http_collector_refuses_redirects_and_sanitizes_errors(self):
        received = []
        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.path)
                self.send_response(302)
                self.send_header("Location", "/secret-target")
                self.end_headers()
            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with self.assertRaises(limits.QuotaError):
                limits._http_json(f"http://127.0.0.1:{server.server_port}/source", headers={"Authorization": "Bearer secret"})
            self.assertEqual(received, ["/source"])
        finally:
            server.shutdown(); server.server_close(); worker.join(2)

    @unittest.skipUnless(shutil.which("node"), "Node is required")
    def test_usage_browser_behavior(self):
        result = subprocess.run(["node", "--test", str(Path(__file__).with_name("test_web_provider_usage.js"))], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class KimiLimitsTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        environment = patch.dict(os.environ, {"KIMI_CODE_HOME": scratch.name})
        environment.start()
        self.addCleanup(environment.stop)
        (self.home / "config.toml").write_text(
            'default_model="m"\n[models.m]\nprovider="managed:kimi-code"\n'
            '[providers."managed:kimi-code"]\nbase_url="https://api.kimi.ai/coding/v1"\n'
            'oauth={storage="file",key="oauth/test"}\n')
        (self.home / "credentials").mkdir()
        self.credential = self.home / "credentials/test.json"
        self.credential.write_text('{"access_token":"credential-fixture","expires_at":1}')
        self.service = limits.ProviderLimits(None, clock=lambda: 100)

    def read(self):
        return next(row for row in self.service.refresh("kimi")["providers"] if row["provider"] == "kimi")

    def test_ratios_and_monthly_contribution(self):
        payload = {"usages": {"limit5h": {"usedRatio": 0},
            "monthTotal": {"usedRatio": 1.05, "resetAt": "2027-01-01T00:00:00Z"},
            "monthCode": {"usedRatio": 0.5}, "limit7d": {"usedRatio": "NaN"}}}
        windows = limits.kimi_windows(payload)
        self.assertEqual([(r["id"], r["used_percent"]) for r in windows],
                         [("five_hour", 0), ("monthly_total", 105), ("monthly_code", 50)])
        self.assertIsNone(windows[0]["resets_at"])
        self.assertEqual(windows[-1]["breakdown_of"], "monthly_total")

    def test_reads_both_windows_through_native_kimi_web(self):
        runtime = self.home / "kimi"
        runtime.write_text(f"#!{sys.executable}\n" + textwrap.dedent("""\
            import json
            import signal
            import sys
            from http.server import BaseHTTPRequestHandler, HTTPServer
            from pathlib import Path
            from socketserver import TCPServer

            class LocalServer(HTTPServer):
                def server_bind(self):
                    # HTTPServer resolves the bound address through reverse DNS only to set
                    # a cosmetic name. That lookup can stall past the readiness deadline on
                    # a hosted macOS runner, so the fixture binds without it.
                    TCPServer.server_bind(self)
                    self.server_name, self.server_port = self.server_address[:2]

            assert sys.argv[1:] == ["web", "--json", "--no-open", "--host", "127.0.0.1", "--port", "0"]

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    assert self.headers.get("Authorization") == "Bearer loopback-fixture"
                    if self.path == "/api/v1/oauth/usage":
                        result = {"kind": "ok", "quota": {"usages": {
                            "limit5h": {"usedRatio": .25, "resetAt": "2026-12-23T00:00:00Z"},
                            "monthTotal": {"usedRatio": .5, "resetAt": "2027-01-01T00:00:00Z"},
                        }}}
                    else:
                        assert self.path == "/api/v1/oauth/userinfo"
                        result = {"kind": "ok", "userInfo": {
                            "userLevelName": "Starter", "nickname": "unpublished-account"
                        }}
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({"data": result}).encode())

            def shutdown(*_):
                Path(__file__).with_name("stopped").touch()
                sys.exit(0)

            signal.signal(signal.SIGTERM, shutdown)
            with LocalServer(("127.0.0.1", 0), Handler) as server:
                print(json.dumps({"origin": f"http://127.0.0.1:{server.server_port}",
                                  "token": "loopback-fixture"}), flush=True)
                server.serve_forever()
            """))
        runtime.chmod(0o700)
        with patch.object(limits, "kimi_runtime", return_value=str(runtime)):
            row = self.read()
        self.assertEqual(row["state"], "ready", row["message"])
        self.assertEqual(row["plan"], "Starter")
        self.assertEqual([(window["id"], window["used_percent"], window["resets_at"]) for window in row["windows"]],
                         [("five_hour", 25, 1797984000), ("monthly_total", 50, 1798761600)])
        self.assertTrue((self.home / "stopped").is_file())
        for secret in ("credential-fixture", "loopback-fixture", "unpublished-account"):
            self.assertNotIn(secret, json.dumps(row))

    def test_account_switch_and_signout_clear_cached_usage(self):
        collect = Mock(return_value={"windows": [{"id": "five_hour", "used_percent": 25}]})
        self.service.collectors["kimi"] = collect
        self.assertEqual(self.read()["state"], "ready")
        self.assertEqual(self.read()["state"], "ready")
        self.assertEqual(collect.call_count, 1)
        self.credential.write_text('{"access_token":"replacement-fixture"}')
        snapshot = next(row for row in self.service.snapshot()["providers"] if row["provider"] == "kimi")
        self.assertEqual(snapshot["windows"], [])
        self.assertEqual(self.read()["state"], "ready")
        self.assertEqual(collect.call_count, 2)
        self.credential.unlink()
        self.assertEqual(self.read()["state"], "sign_in_required")
        self.assertEqual(self.read()["windows"], [])
        self.assertEqual(collect.call_count, 2)

    def test_credential_rotation_during_collection_retries_the_read(self):
        def before_rotation():
            self.credential.write_text('{"access_token":"rotated-fixture"}')
            return {"windows": [{"id": "five_hour", "used_percent": 25}]}

        outcomes = iter([before_rotation, lambda: {"windows": [{"id": "five_hour", "used_percent": 50}]}])
        collect = Mock(side_effect=lambda: next(outcomes)())
        self.service.collectors["kimi"] = collect
        self.assertEqual(self.read()["windows"][0]["used_percent"], 50)
        self.assertEqual(self.read()["windows"][0]["used_percent"], 50)
        self.assertEqual(collect.call_count, 2)

    def test_native_forbidden_reports_unavailable_without_echoing_provider_error(self):
        response = Mock(status=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"data":{"kind":"error","status":403,"message":"private diagnostics"}}'
        with patch.object(limits.http.client.HTTPConnection, "getresponse", return_value=response), \
             patch.object(limits.http.client.HTTPConnection, "request"):
            with self.assertRaises(limits.QuotaError) as error:
                limits._kimi_web_read(1234, "loopback-fixture", "usage")
        self.assertEqual(error.exception.state, "unavailable")
        self.assertEqual(str(error.exception), "Kimi Code did not provide account limits for this account.")
