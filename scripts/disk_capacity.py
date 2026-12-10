"""Free-space preflight for heavy test suites and application builds.

A full suite or app build writes several GiB of compiler caches, bundles and
temporary copies. Starting one on a nearly full disk can fill the volume and
stop every running agent, so these entrypoints refuse to start below a fixed
floor. ``AGENT_COORD_ALLOW_LOW_DISK=1`` is the explicit emergency override, and
hosted CI runners, which are ephemeral and smaller than the floor, set it.
"""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys

MINIMUM_FREE_BYTES = 30 * 1024**3
OVERRIDE_VARIABLE = "AGENT_COORD_ALLOW_LOW_DISK"
GIB = 1024**3


class InsufficientDiskSpace(RuntimeError):
    """The volume holds less free space than a heavy operation requires."""


def container_free_bytes(path: str = "/") -> tuple[int, str]:
    """Free bytes available to new files, and the source of the measurement.

    On macOS, ``diskutil`` reports APFS container free space, which is current;
    ``statvfs`` can lag behind deletions that APFS frees asynchronously. A sealed
    system volume reports ``FreeSpace`` as zero, so zero is not a measurement.
    """
    if sys.platform == "darwin":
        try:
            completed = subprocess.run(["/usr/sbin/diskutil", "info", "-plist", path],
                                       capture_output=True, timeout=15, check=True)
            info = plistlib.loads(completed.stdout)
        except (OSError, subprocess.SubprocessError, plistlib.InvalidFileException, ValueError):
            info = {}
        for key in ("APFSContainerFree", "FreeSpace"):
            value = info.get(key)
            if type(value) is int and value > 0:
                return value, "diskutil " + key
    stats = os.statvfs(path)
    return stats.f_bavail * stats.f_frsize, "statvfs"


def require_free_space(purpose: str, *, path: str = "/", minimum: int = MINIMUM_FREE_BYTES,
                       environ=None, measure=None, stream=None) -> dict:
    """Return the measurement, or raise InsufficientDiskSpace below ``minimum``."""
    environ = os.environ if environ is None else environ
    measure = container_free_bytes if measure is None else measure
    stream = sys.stderr if stream is None else stream
    free, source = measure(path)
    result = {"purpose": purpose, "path": path, "free_bytes": free, "minimum_bytes": minimum, "source": source}
    if free >= minimum:
        return dict(result, status="sufficient")
    summary = (f"{free / GIB:.1f} GiB free on the volume containing {path} ({source}); "
               f"{purpose} requires at least {minimum / GIB:.0f} GiB.")
    if environ.get(OVERRIDE_VARIABLE) == "1":
        print(f"Warning: {summary} Continuing because {OVERRIDE_VARIABLE}=1.", file=stream, flush=True)
        return dict(result, status="override")
    raise InsufficientDiskSpace(
        f"Refusing to start: {summary} Reclaim space first (for example old build/ outputs, "
        f"temporary files in $TMPDIR, or package caches), or set {OVERRIDE_VARIABLE}=1 to "
        "override in an emergency."
    )
