from __future__ import annotations

import gzip
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord import runtime_log


class ClientLeftTests(unittest.TestCase):
    def test_only_a_closed_client_has_left_and_its_input_is_kept(self):
        client, server = socket.socketpair()
        with server:
            with client:
                self.assertFalse(runtime_log.client_left(server))
                client.sendall(b"next")
                self.assertFalse(runtime_log.client_left(server))
                self.assertEqual(server.recv(4), b"next")
            self.assertTrue(runtime_log.client_left(server))


class AbandonedRequestsTests(unittest.TestCase):
    def test_reports_the_first_then_one_summary_a_minute(self):
        now, lines = [100.0], []
        abandoned = runtime_log.AbandonedRequests(clock=lambda: now[0], write=lines.append)
        abandoned.record("identity")
        self.assertEqual(len(lines), 1)
        for _ in range(40):
            abandoned.record("identity")
        abandoned.record("client-request")
        self.assertEqual(len(lines), 1)
        now[0] += runtime_log.SUMMARY_INTERVAL_SECONDS
        abandoned.record(None)
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].endswith(": client-request 1, identity 40, unknown 1"), lines[1])


class RotationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.log = self.directory / runtime_log.LOG_NAME

    def archive(self, number):
        return gzip.decompress((self.directory / f"runtime.log.{number}.gz").read_bytes())

    def test_absent_or_small_log_is_unchanged(self):
        self.assertIsNone(runtime_log.rotate(self.directory))
        self.log.write_bytes(b"x" * 10)
        self.assertIsNone(runtime_log.rotate(self.directory, maximum_bytes=10))
        self.assertEqual(os.listdir(self.directory), ["runtime.log"])

    def test_open_writers_continue_in_the_emptied_log(self):
        with self.log.open("ab", buffering=0) as writer:
            writer.write(b"before\n" * 100)
            result = runtime_log.rotate(self.directory, maximum_bytes=10)
            writer.write(b"after\n")
        self.assertEqual(result["archived_bytes"], 700)
        self.assertEqual(self.archive(1), b"before\n" * 100)
        self.assertEqual(self.log.read_bytes(), b"after\n")
        self.assertEqual((self.directory / "runtime.log.1.gz").stat().st_mode & 0o077, 0)

    def test_lines_written_during_compression_are_archived(self):
        self.log.write_bytes(b"early\n")
        synchronize = os.fsync

        def append_then_synchronize(descriptor):
            with self.log.open("ab") as writer:
                writer.write(b"late\n")
            synchronize(descriptor)

        with patch.object(runtime_log.os, "fsync", side_effect=append_then_synchronize):
            runtime_log.rotate(self.directory, maximum_bytes=1)
        self.assertEqual(self.archive(1), b"early\nlate\n")

    def test_only_the_newest_archives_are_retained(self):
        for number in range(1, 6):
            self.log.write_bytes(b"%d" % number * 20)
            runtime_log.rotate(self.directory, maximum_bytes=10)
        self.assertEqual([self.archive(number)[:1] for number in (1, 2, 3)], [b"5", b"4", b"3"])
        self.assertEqual(len(list(self.directory.iterdir())), 4)

    def test_failed_archive_leaves_the_log_intact(self):
        self.log.write_bytes(b"evidence" * 10)
        with patch.object(runtime_log.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            runtime_log.rotate(self.directory, maximum_bytes=10)
        self.assertEqual(self.log.read_bytes(), b"evidence" * 10)
        self.assertEqual(os.listdir(self.directory), ["runtime.log"])


if __name__ == "__main__":
    unittest.main()
