"""Verify exclusive benchmark scheduling with subprocess barriers, without timing assertions."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts/run_tests.py"


class SuiteExecutionTests(unittest.TestCase):
    def test_exclusive_suite_waits_for_parallel_workers_and_runs_once(self):
        self.verify_schedule(exclusive_first=False)

    def test_exclusive_suite_precedes_parallel_workers_when_requested(self):
        self.verify_schedule(exclusive_first=True)

    def verify_schedule(self, *, exclusive_first):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixtures = root / "tests"
            fixtures.mkdir()
            shared = "import atexit, pathlib, time, unittest\nROOT = pathlib.Path(" + repr(str(root)) + ")\n"
            shared += f"EXCLUSIVE_FIRST = {exclusive_first!r}\n"
            (fixtures / "test_a_exclusive.py").write_text(shared + '''
def record(event):
    with (ROOT / "exclusive-events").open("a") as stream:
        stream.write(event + "\\n")
def setUpModule():
    record("setup")
def tearDownModule():
    record("teardown")
class ExclusiveTests(unittest.TestCase):
    requires_exclusive_execution = True
    def test_worker_boundaries(self):
        (ROOT / "exclusive-started").touch()
        for worker in ("b", "c"):
            if EXCLUSIVE_FIRST:
                self.assertFalse((ROOT / (worker + "-started")).exists())
            else:
                self.assertTrue((ROOT / (worker + "-exited")).exists())
        record("exclusive-test")
class UnmarkedTests(unittest.TestCase):
    def test_preserve_intact_module(self):
        self.assertEqual((ROOT / "exclusive-events").read_text().splitlines(), ["setup", "exclusive-test"])
        record("unmarked-test")
''')
            for name in ("b", "c"):
                (fixtures / f"test_{name}_parallel.py").write_text(shared + f'''
class ParallelTests(unittest.TestCase):
    def test_complete(self):
        if EXCLUSIVE_FIRST:
            self.assertEqual((ROOT / "exclusive-events").read_text().splitlines()[-1], "teardown")
        atexit.register(lambda: (ROOT / "{name}-exited").touch())
        (ROOT / "{name}-started").touch()
        deadline = time.monotonic() + 20
        while not (ROOT / "release-workers").is_file():
            if time.monotonic() >= deadline:
                self.fail("The scheduling fixture did not release its workers")
            time.sleep(.01)
        (ROOT / "{name}-completed").touch()
''')
            report = root / "report.json"
            with (root / "runner.log").open("w") as log:
                process = subprocess.Popen([sys.executable, "-W", "error::ResourceWarning", str(RUNNER),
                    *(["--exclusive-first"] if exclusive_first else []), "--jobs", "2", "--start-directory", str(fixtures), "--report", str(report)],
                    stdout=log, stderr=subprocess.STDOUT)
                try:
                    deadline = time.monotonic() + 30
                    while not all((root / f"{name}-started").is_file() for name in ("b", "c")):
                        if process.poll() is not None or time.monotonic() >= deadline:
                            self.fail("Both scheduling fixtures did not start: " + (root / "runner.log").read_text())
                        time.sleep(.01)
                    (root / "release-workers").touch()
                    code = process.wait(timeout=30)
                finally:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=30)
            self.assertEqual(code, 0, (root / "runner.log").read_text())
            self.assertTrue((root / "exclusive-started").is_file())
            result = json.loads(report.read_text())
            self.assertEqual(len(result["discovered"]), 4)
            self.assertCountEqual(result["started"], result["discovered"])
            self.assertEqual(len(result["started"]), len(set(result["started"])))
            self.assertEqual(result["integrity_errors"], [])
            self.assertTrue(result["successful"])
            exclusive = result["units"][0 if exclusive_first else -1]
            self.assertEqual(exclusive["execution_mode"], "exclusive")
            self.assertEqual(exclusive["tests_run"], 2)
            self.assertEqual((root / "exclusive-events").read_text().splitlines(),
                             ["setup", "exclusive-test", "unmarked-test", "teardown"])
