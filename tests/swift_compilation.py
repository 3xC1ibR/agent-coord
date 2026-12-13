"""Swift compilation for tests without temporary-directory leaks.

Each test used to give swiftc a module cache inside its own temporary
directory. That cache is 120-190 MB, is rebuilt by every test, and survives
cleanup: when a compile times out, ``subprocess.run`` kills only the swiftc
driver, and its ``swift-frontend`` children keep writing the cache after the
directory was removed, recreating it. Tests therefore share one module cache
under ``build/`` (Clang locks concurrent module builds), and a timed-out or
interrupted compile has every descendant process stopped before the caller's
cleanup runs.

A linked git worktree uses the cache of its main checkout. A new worktree would
otherwise start with an empty cache, and every Swift test of its first run would
wait for the same modules to be rebuilt while its own compile limit elapsed.
"""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def main_checkout(root: Path) -> Path:
    """The checkout that owns the repository; ``root`` itself unless it is a linked worktree."""
    pointer = root / ".git"
    try:
        # A linked worktree has a ``.git`` file naming its administrative directory,
        # whose ``commondir`` file leads to the repository's ``.git`` directory.
        if pointer.is_file() and pointer.read_text().startswith("gitdir:"):
            administrative = Path(pointer.read_text().split(":", 1)[1].strip())
            common = (administrative / (administrative / "commondir").read_text().strip()).resolve()
            if common.name == ".git" and common.is_dir():
                return common.parent
    except OSError:
        pass
    return root


MODULE_CACHE = main_checkout(ROOT) / "build/macos/module-cache"
DEFAULT_TIMEOUT = 300


def descendants(pid: int) -> list[int]:
    """Process IDs below ``pid``, children before grandchildren."""
    try:
        listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True,
                                 timeout=10, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    children = {}
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdigit() and fields[1].isdigit():
            children.setdefault(int(fields[1]), []).append(int(fields[0]))
    found, frontier = [], [pid]
    while frontier:
        frontier = [child for parent in frontier for child in children.get(parent, ())]
        found.extend(frontier)
    return found


def terminate_tree(process: subprocess.Popen) -> None:
    """Stop a running process and every descendant, then reap it."""
    # Record descendants while the leader is alive: orphans are reparented to launchd.
    members = descendants(process.pid)
    for pid in [process.pid, *members]:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    process.communicate()


def run_process_tree(command: list[str], *, timeout: float = DEFAULT_TIMEOUT) -> subprocess.CompletedProcess:
    """Run ``command`` capturing text output; stop its whole tree if it does not finish."""
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except BaseException:
        terminate_tree(process)
        raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def run_swift_compiler(command: list[str], *, timeout: float = DEFAULT_TIMEOUT) -> subprocess.CompletedProcess:
    """Run a ``swiftc`` command line with the shared module cache."""
    command = list(command)
    if "-module-cache-path" in command:
        raise ValueError("The shared module cache is supplied by run_swift_compiler.")
    position = command.index("swiftc") + 1
    MODULE_CACHE.mkdir(parents=True, exist_ok=True)
    command[position:position] = ["-module-cache-path", str(MODULE_CACHE)]
    return run_process_tree(command, timeout=timeout)
