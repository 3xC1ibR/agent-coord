"""Keep cleanup on one thread from closing a SQLite connection another thread is using.

SQLite frees a statement when its connection closes. If another thread is
still stepping through that statement, the process ends with a segmentation
fault. Exit cleanup is where this happens: it runs while daemon threads do.
"""
from __future__ import annotations

import threading


class ConnectionUse:
    """Whether a thread is using a connection, shared with the connection's cleanup."""

    __slots__ = ("lock", "active")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active = False


def close_unless_in_use(connection, use: ConnectionUse) -> None:
    """Close an idle connection. Leave one in use to its thread or the exiting process.

    A held lock means the connection is being taken or returned. Waiting could
    block forever in a forked child, whose copy of the lock has no owner.
    """
    if not use.lock.acquire(blocking=False):
        return
    try:
        if not use.active:
            connection.close()
    finally:
        use.lock.release()
