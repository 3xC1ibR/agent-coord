"""Tests leave no temporary state behind, including after a compile times out."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

import swift_compilation
from swift_compilation import MODULE_CACHE, run_process_tree, run_swift_compiler

TESTS = Path(__file__).resolve().parent
WINDOW_STATE_PREFIX = "ribbon-window-state-"


def process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class ProcessTreeTests(unittest.TestCase):
    def test_timed_out_command_has_every_descendant_stopped(self):
        with tempfile.TemporaryDirectory() as directory:
            record = Path(directory) / "descendant.pid"
            script = f"sleep 60 & echo $! > {record}; wait"
            with self.assertRaises(subprocess.TimeoutExpired):
                run_process_tree(["/bin/sh", "-c", script], timeout=1)
            descendant = int(record.read_text())
        deadline = time.monotonic() + 5
        while process_exists(descendant) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(process_exists(descendant), "A descendant outlived its timed-out compile")

    def test_compiler_receives_the_shared_module_cache(self):
        with patch.object(swift_compilation, "run_process_tree") as run:
            run_swift_compiler(["xcrun", "swiftc", "main.swift"], timeout=5)
        command = run.call_args.args[0]
        self.assertEqual(command, ["xcrun", "swiftc", "-module-cache-path", str(MODULE_CACHE), "main.swift"])
        with self.assertRaises(ValueError):
            run_swift_compiler(["swiftc", "-module-cache-path", "/tmp/private", "main.swift"])

    def test_a_linked_worktree_uses_the_module_cache_of_its_main_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            main = Path(directory).resolve() / "repository"
            administrative = main / ".git/worktrees/linked"
            administrative.mkdir(parents=True)
            (administrative / "commondir").write_text("../..\n")
            linked = main / ".worktrees/linked"
            linked.mkdir(parents=True)
            (linked / ".git").write_text(f"gitdir: {administrative}\n")
            self.assertEqual(swift_compilation.main_checkout(linked), main)
            self.assertEqual(swift_compilation.main_checkout(main), main)
            # A pointer that does not lead to a repository leaves the cache in the checkout itself.
            (linked / ".git").write_text(f"gitdir: {main / 'absent'}\n")
            self.assertEqual(swift_compilation.main_checkout(linked), linked)

    def test_no_test_gives_the_compiler_a_private_module_cache(self):
        offenders = [path.name for path in TESTS.glob("test*.py")
                     if path.name != Path(__file__).name and "-module-cache-path" in path.read_text()]
        self.assertEqual(offenders, [])


DRIVER = textwrap.dedent("""
    import sys, unittest
    sys.path.insert(0, sys.argv[1])
    import swift_compilation
    import test_macos_window_restoration as module
    if sys.argv[2] == "timeout":
        real = swift_compilation.run_swift_compiler
        module.run_swift_compiler = lambda command, timeout=None: real(command, timeout=0.5)
    suite = unittest.defaultTestLoader.loadTestsFromModule(module)
    result = unittest.TextTestRunner(stream=sys.stderr, verbosity=0).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
""")


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("swiftc"), "macOS Swift compiler required")
class WindowStateTemporaryDirectoryTests(unittest.TestCase):
    def run_window_restoration(self, mode: str) -> tuple[subprocess.CompletedProcess, list[str]]:
        with tempfile.TemporaryDirectory() as scratch:
            environment = dict(os.environ, TMPDIR=scratch)
            completed = subprocess.run([sys.executable, "-c", DRIVER, str(TESTS), mode], env=environment,
                                       capture_output=True, text=True, timeout=600)
            # A surviving compiler would recreate the directory after cleanup.
            time.sleep(2)
            leaked = sorted(name for name in os.listdir(scratch) if name.startswith(WINDOW_STATE_PREFIX))
        return completed, leaked

    def test_suite_leaves_no_window_state_directory(self):
        completed, leaked = self.run_window_restoration("normal")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(leaked, [])

    def test_timed_out_compile_leaves_no_window_state_directory(self):
        _, leaked = self.run_window_restoration("timeout")
        self.assertEqual(leaked, [])


if __name__ == "__main__":
    unittest.main()
