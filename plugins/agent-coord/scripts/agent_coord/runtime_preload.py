"""Import candidate code before the owner releases its database for trial startup."""
from __future__ import annotations

import os
from pathlib import Path
import runpy
import sys


def main():
    ready_fd, start_fd = map(int, sys.argv[1:3])
    arguments = sys.argv[3:]
    sys.argv = [arguments[0]]
    sys.path[0] = str(Path(arguments[0]).parent)
    libraries = Path(sys.path[0]) / "push-libs"
    if libraries.is_dir():
        sys.path.insert(0, str(libraries))

    # Use the candidate interpreter and package path. Opening the coordination
    # store or running its entry point here would permit premature migrations.
    from agent_coord import coordinator_projection, desktop_runtime, ui
    # CoordinationStore and BrowserSessions load these services lazily. Import
    # their code here and leave store initialization behind the snapshot barrier.
    from agent_coord import (asks, dispatch_runtime, event_subscriptions, reviews, runtime_requests,
                             session_control, sidecars, threads, turn_watchdog)

    if libraries.is_dir():
        # Load the signed native dependencies while the old coordinator still
        # serves requests. This availability check opens no store or connection.
        from agent_coord.web_push import PushTransport
        PushTransport()

    desktop_runtime.schema_fingerprint()
    os.write(ready_fd, b"warm\n")
    if os.read(start_fd, 32) == b"start\n":
        sys.argv = arguments
        runpy.run_path(arguments[0], run_name="__main__")


if __name__ == "__main__":
    main()
