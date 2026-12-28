from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from measure_database_contention import (
    P95_LIMITS_MS, budget_failures, measure_with_repetition, only_latency_limits_failed,
)


class DatabaseContentionGateTests(unittest.TestCase):
    def setUp(self):
        self.report = {
            "error_count": 0,
            "streaming_state_sqlite_writes": 0,
            "streamed_frames": 10,
            "completed_receipts": 1,
            "metrics": {"admission_timeouts": 0},
        }
        for name in P95_LIMITS_MS["standard"]:
            self.report[name] = {"samples": 1, "p95_ms": 1}

    def test_hosted_limits_apply_only_to_wall_time_and_still_fail_above_budget(self):
        self.report["send_accept_latency"]["p95_ms"] = 25.802
        self.assertTrue(budget_failures(self.report, P95_LIMITS_MS["standard"]))
        for profile in ("github-macos-15", "github-ubuntu-24.04"):
            limits = P95_LIMITS_MS[profile]
            self.report["send_accept_latency"]["p95_ms"] = 25.802
            self.assertEqual(budget_failures(self.report, limits), [])
            for name, limit in limits.items():
                with self.subTest(profile=profile, metric=name):
                    self.report[name]["p95_ms"] = limit + 0.001
                    self.assertTrue(budget_failures(self.report, limits))
                    self.report[name]["p95_ms"] = 1

    def test_correctness_and_workload_coverage_are_blocking_in_both_profiles(self):
        self.report.update(error_count=1, streaming_state_sqlite_writes=1, streamed_frames=0, completed_receipts=0)
        self.report["open_latency"]["samples"] = 0
        self.report["metrics"]["admission_timeouts"] = 1
        for profile, limits in P95_LIMITS_MS.items():
            with self.subTest(profile=profile):
                self.assertCountEqual(budget_failures(self.report, limits), [
                    "workload errors", "streaming turns wrote to state.sqlite3 (1 scopes)",
                    "no frames streamed during concurrent workload", "writer admission timeout",
                    "completed receipt count differs from accepted send count", "no open_latency samples",
                ])

    def measurements(self, *send_p95, admission_timeouts=0):
        limits = P95_LIMITS_MS["standard"]
        reports = []
        for value in send_p95:
            report = {**self.report, "p95_limits_ms": limits, "metrics": {"admission_timeouts": admission_timeouts}}
            report["send_accept_latency"] = {"samples": 1, "p95_ms": value}
            report["budget_failures"] = budget_failures(report, limits)
            reports.append(report)
        return iter(reports)

    def test_only_a_p95_limit_failure_is_measured_again_and_every_attempt_is_reported(self):
        pending = self.measurements(15.4, 16.1, 9.0)
        result = measure_with_repetition(3, lambda: next(pending))
        self.assertEqual(result["budget_failures"], [])
        self.assertEqual([attempt["send_accept_latency"] for attempt in result["attempts"]], [15.4, 16.1, 9.0])
        self.assertEqual(next(self.measurements(1), None)["budget_failures"], [])

        pending = self.measurements(20.0, 21.0, 22.0, 1.0)
        result = measure_with_repetition(3, lambda: next(pending))
        self.assertEqual(result["budget_failures"], ["send_accept_latency p95 (22.0 ms) exceeds 15 ms"])
        self.assertEqual(len(result["attempts"]), 3)

        pending = self.measurements(20.0, 1.0)
        result = measure_with_repetition(1, lambda: next(pending))
        self.assertTrue(result["budget_failures"])
        self.assertEqual(len(result["attempts"]), 1)

    def test_a_correctness_failure_is_never_measured_again(self):
        pending = self.measurements(20.0, 1.0, admission_timeouts=1)
        result = measure_with_repetition(3, lambda: next(pending))
        self.assertIn("writer admission timeout", result["budget_failures"])
        self.assertEqual(len(result["attempts"]), 1)
        self.assertFalse(only_latency_limits_failed([]))
        self.assertFalse(only_latency_limits_failed(["workload errors", "open_latency p95 (16 ms) exceeds 15 ms"]))
        self.assertFalse(only_latency_limits_failed(["no open_latency samples"]))
        self.assertTrue(only_latency_limits_failed(["open_latency p95 (16 ms) exceeds 15 ms"]))
