"""The summary of an Antigravity compaction is read from a bounded tail of its native transcript."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord import antigravity_checkpoints
from agent_coord.antigravity_checkpoints import brain_roots, latest_summary, summary_text


class CheckpointSummaryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.profile = Path(directory.name)
        self.roots = brain_roots(self.profile)

    def write(self, native, steps, root=0):
        logs = self.roots[root] / native / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        path = logs / "transcript_full.jsonl"
        path.write_text("".join(json.dumps(step) + "\n" for step in steps))
        return path

    def test_newest_checkpoint_wins_and_later_steps_are_skipped(self):
        self.write("native", [
            {"type": "CHECKPOINT", "created_at": "2026-12-14T20:00:00Z", "content": "# First"},
            {"type": "PLANNER_RESPONSE", "content": "work"},
            {"type": "CHECKPOINT", "created_at": "2026-12-14T21:00:00Z", "content": "# Second"},
            {"type": "USER_INPUT", "content": "next"},
        ])
        self.assertEqual(latest_summary(self.roots, "native"), {"summary": "# Second", "createdAt": "2026-12-14T21:00:00Z"})

    def test_standalone_profile_layout_is_read_when_the_acp_layout_is_absent(self):
        self.assertEqual(self.roots, [self.profile / "antigravity-acp" / "brain", self.profile / "brain"])
        self.write("native", [{"type": "CHECKPOINT", "created_at": "2026-12-14T21:00:00Z", "content": "Standalone"}], root=1)
        self.assertEqual(latest_summary(self.roots, "native")["summary"], "Standalone")

    def test_since_rejects_a_checkpoint_from_an_earlier_compaction(self):
        self.write("native", [{"type": "CHECKPOINT", "created_at": "2026-12-14T21:00:00Z", "content": "Old"}])
        written = 1797282000.0  # 2026-12-14T21:00:00Z
        self.assertIsNone(latest_summary(self.roots, "native", since=written + 20 * 60))
        self.assertEqual(latest_summary(self.roots, "native", since=written + 60)["summary"], "Old",
                         "provider clock skew within the allowance is tolerated")

    def test_missing_malformed_and_unsafe_inputs_yield_nothing(self):
        self.assertIsNone(latest_summary(self.roots, "absent"))
        for native in (None, "", "..", "a/b"):
            self.assertIsNone(latest_summary(self.roots, native))
        path = self.write("broken", [{"type": "PLANNER_RESPONSE"}])
        with path.open("a") as stream:
            stream.write('{"type": "CHECKPOINT", "content": \n')
            stream.write(json.dumps({"type": "CHECKPOINT", "content": "   "}) + "\n")
        self.assertIsNone(latest_summary(self.roots, "broken"))

    def test_scan_is_bounded_to_the_tail(self):
        steps = [{"type": "CHECKPOINT", "created_at": "2026-12-14T21:00:00Z", "content": "Too early"}]
        steps += [{"type": "PLANNER_RESPONSE", "content": "y" * 1000} for _ in range(400)]
        self.write("long", steps)
        with patch.object(antigravity_checkpoints, "SCAN_BYTES", 64 * 1024), \
                patch.object(antigravity_checkpoints, "CHUNK_BYTES", 8 * 1024):
            self.assertIsNone(latest_summary(self.roots, "long"))
        with patch.object(antigravity_checkpoints, "CHUNK_BYTES", 8 * 1024):
            self.assertEqual(latest_summary(self.roots, "long")["summary"], "Too early",
                             "lines spanning chunk boundaries are reassembled")

    def test_summary_text_removes_wrapper_tags_and_bounds_length(self):
        self.assertEqual(summary_text("\n<summary>\nBody\n</summary>\n"), "Body")
        with patch.object(antigravity_checkpoints, "SUMMARY_CHARACTERS", 10):
            self.assertEqual(summary_text("0123456789abcdef"), "0123456789\n\n[6 characters omitted]")


if __name__ == "__main__":
    unittest.main()
