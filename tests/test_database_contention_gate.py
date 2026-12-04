from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from measure_database_contention import P95_LIMITS_MS, budget_failures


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
        limits = P95_LIMITS_MS["github-macos-15"]
        self.assertEqual(budget_failures(self.report, limits), [])
        for name, limit in limits.items():
            with self.subTest(metric=name):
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
