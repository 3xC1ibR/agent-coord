"""Keep the detached runtime's log readable and bounded.

Every process that writes ``runtime.log`` inherits a descriptor opened for
appending, so the file can be archived and truncated in place while they run.
"""
from __future__ import annotations

from collections import Counter
from contextlib import suppress
import gzip
import os
from pathlib import Path
import socket
import sys
import threading
import time
import uuid

LOG_NAME = "runtime.log"
MAXIMUM_LOG_BYTES = 16 * 1024 * 1024
RETAINED_ARCHIVES = 3
SUMMARY_INTERVAL_SECONDS = 60


class AbandonedRequests:
    """Count clients that disconnected before their reply; report at most once a minute.

    A client that stops waiting is ordinary. A traceback for each one hides the
    failures that matter, while the count by action still shows a slow runtime.
    """

    def __init__(self, *, clock=time.monotonic, write=None):
        self._clock = clock
        self._write = write or (lambda line: print(line, file=sys.stderr, flush=True))
        self._lock = threading.Lock()
        self._counts = Counter()
        self._reported_at = None

    def record(self, action) -> None:
        with self._lock:
            self._counts[action if isinstance(action, str) and len(action) <= 40 else "unknown"] += 1
            now = self._clock()
            if self._reported_at is not None and now - self._reported_at < SUMMARY_INTERVAL_SECONDS:
                return
            counts, self._counts, self._reported_at = self._counts, Counter(), now
        summary = ", ".join(f"{name} {count}" for name, count in sorted(counts.items()))
        with suppress(OSError):
            self._write(time.strftime("%Y-%m-%dT%H:%M:%S%z")
                        + " Control clients disconnected before their reply since the last report: " + summary)


def client_left(connection) -> bool:
    """Whether the client closed its connection, asked without consuming input or waiting.

    A short reply does not tell: the system accepts all of it before it learns
    that nobody receives it, so writing fails only for some of these clients.
    """
    try:
        return connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b""
    except BlockingIOError:
        return False


def _archive(directory: Path, number: int) -> Path:
    return directory / f"{LOG_NAME}.{number}.gz"


def rotate(directory, *, maximum_bytes=MAXIMUM_LOG_BYTES) -> dict | None:
    """Compress an oversized log into the newest archive and empty it in place.

    Returns None when the log is absent or within its limit. The log is emptied
    only after its archive is durable. A line written between the last read and
    the truncation is lost; the final read keeps that interval to microseconds.
    """
    directory = Path(directory)
    path = directory / LOG_NAME
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return None
    if size <= maximum_bytes:
        return None
    temporary = directory / f".{LOG_NAME}.{uuid.uuid4().hex}"
    try:
        with path.open("r+b") as log:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as raw:
                with gzip.GzipFile(filename="", fileobj=raw, mode="wb", compresslevel=6) as archive:
                    archived = 0
                    while chunk := log.read(1024 * 1024):
                        archive.write(chunk)
                        archived += len(chunk)
                raw.flush()
                os.fsync(raw.fileno())
                # Lines appended during compression go into a second gzip member.
                late = log.read()
                if late:
                    raw.write(gzip.compress(late))
                    raw.flush()
                    archived += len(late)
                for number in range(RETAINED_ARCHIVES, 1, -1):
                    with suppress(FileNotFoundError):
                        os.replace(_archive(directory, number - 1), _archive(directory, number))
                os.replace(temporary, _archive(directory, 1))
                log.truncate(0)
        return {"archived_bytes": archived, "archive": str(_archive(directory, 1)),
                "archive_bytes": _archive(directory, 1).stat().st_size}
    finally:
        temporary.unlink(missing_ok=True)
