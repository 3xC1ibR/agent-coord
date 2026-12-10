"""The 30 GiB free-space floor for heavy test suites and application builds."""
from __future__ import annotations

import importlib.util
import io
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import disk_capacity
from disk_capacity import GIB, MINIMUM_FREE_BYTES, OVERRIDE_VARIABLE, InsufficientDiskSpace, require_free_space


def measured(free):
    return lambda path: (free, "test measurement")


class FreeSpaceFloorTests(unittest.TestCase):
    def test_floor_is_thirty_gibibytes(self):
        self.assertEqual(MINIMUM_FREE_BYTES, 30 * 1024**3)

    def test_below_the_floor_refuses_with_an_actionable_diagnostic(self):
        with self.assertRaises(InsufficientDiskSpace) as raised:
            require_free_space("the test suite", environ={}, measure=measured(MINIMUM_FREE_BYTES - 1))
        message = str(raised.exception)
        self.assertIn("30.0 GiB free", message)
        self.assertIn("requires at least 30 GiB", message)
        self.assertIn(OVERRIDE_VARIABLE + "=1", message)
        with self.assertRaises(InsufficientDiskSpace):
            require_free_space("the test suite", environ={}, measure=measured(int(12.5 * GIB)))

    def test_at_or_above_the_floor_proceeds_silently(self):
        for free in (MINIMUM_FREE_BYTES, 112 * GIB):
            stream = io.StringIO()
            result = require_free_space("the test suite", environ={}, measure=measured(free), stream=stream)
            self.assertEqual(result["status"], "sufficient")
            self.assertEqual(result["free_bytes"], free)
            self.assertEqual(stream.getvalue(), "")

    def test_explicit_override_proceeds_with_a_warning(self):
        stream = io.StringIO()
        result = require_free_space("building Ribbon Field", environ={OVERRIDE_VARIABLE: "1"},
                                    measure=measured(5 * GIB), stream=stream)
        self.assertEqual(result["status"], "override")
        self.assertIn("Warning: 5.0 GiB free", stream.getvalue())
        for value in ("", "0", "true", "yes"):
            with self.assertRaises(InsufficientDiskSpace, msg=value):
                require_free_space("the test suite", environ={OVERRIDE_VARIABLE: value}, measure=measured(5 * GIB))


class MeasurementTests(unittest.TestCase):
    def diskutil(self, info=None, error=None):
        def run(command, **_):
            self.assertEqual(command, ["/usr/sbin/diskutil", "info", "-plist", "/"])
            if error:
                raise error
            return subprocess.CompletedProcess(command, 0, plistlib.dumps(info), b"")
        return patch.object(disk_capacity.subprocess, "run", side_effect=run)

    def test_darwin_reads_apfs_container_free_space(self):
        with patch.object(disk_capacity.sys, "platform", "darwin"), \
                self.diskutil({"APFSContainerFree": 110865297408, "FreeSpace": 0}):
            self.assertEqual(disk_capacity.container_free_bytes("/"), (110865297408, "diskutil APFSContainerFree"))

    def test_darwin_uses_free_space_when_the_container_value_is_absent(self):
        with patch.object(disk_capacity.sys, "platform", "darwin"), self.diskutil({"FreeSpace": 40 * GIB}):
            self.assertEqual(disk_capacity.container_free_bytes("/"), (40 * GIB, "diskutil FreeSpace"))

    def test_statvfs_fallback_when_diskutil_is_unavailable(self):
        stats = os.statvfs("/")
        expected = stats.f_bavail * stats.f_frsize
        with patch.object(disk_capacity.sys, "platform", "darwin"), \
                self.diskutil(error=subprocess.TimeoutExpired("diskutil", 15)), \
                patch.object(disk_capacity.os, "statvfs", return_value=stats):
            self.assertEqual(disk_capacity.container_free_bytes("/"), (expected, "statvfs"))
        with patch.object(disk_capacity.sys, "platform", "darwin"), self.diskutil({"FreeSpace": 0}), \
                patch.object(disk_capacity.os, "statvfs", return_value=stats):
            self.assertEqual(disk_capacity.container_free_bytes("/")[1], "statvfs")
        with patch.object(disk_capacity.sys, "platform", "linux"), \
                patch.object(disk_capacity.subprocess, "run", side_effect=AssertionError("diskutil is macOS only")):
            self.assertEqual(disk_capacity.container_free_bytes("/")[1], "statvfs")


class EntrypointTests(unittest.TestCase):
    def low_disk(self):
        environment = {key: value for key, value in os.environ.items() if key != OVERRIDE_VARIABLE}
        return (patch.dict(os.environ, environment, clear=True),
                patch.object(disk_capacity, "container_free_bytes", return_value=(3 * GIB, "test measurement")))

    def test_test_runner_fails_fast_below_the_floor(self):
        import run_tests
        environment, measurement = self.low_disk()
        with tempfile.TemporaryDirectory() as directory, environment, measurement, \
                patch.object(run_tests.unittest.defaultTestLoader, "discover",
                             side_effect=AssertionError("discovery must not start")), \
                patch("sys.stderr", new_callable=io.StringIO) as stderr:
            with self.assertRaises(SystemExit) as raised:
                run_tests.main(["--report", str(Path(directory) / "report.json")])
            self.assertFalse((Path(directory) / "report.json").exists())
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("Refusing to start: 3.0 GiB free", stderr.getvalue())

    @unittest.skipUnless(sys.platform == "darwin", "the app builder runs on macOS")
    def test_app_build_fails_fast_below_the_floor(self):
        specification = importlib.util.spec_from_file_location("ribbon_build", ROOT / "desktop/macos/build.py")
        build = importlib.util.module_from_spec(specification)
        specification.loader.exec_module(build)
        environment, measurement = self.low_disk()
        with environment, measurement, \
                patch.object(build, "resolve_signing_identity", side_effect=AssertionError("signing must not start")), \
                patch.object(sys, "argv", ["build.py", "--sign-identity", "-"]), \
                patch("sys.stderr", new_callable=io.StringIO) as stderr:
            with self.assertRaises(SystemExit) as raised:
                build.main()
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("building Ribbon Field requires at least 30 GiB", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
