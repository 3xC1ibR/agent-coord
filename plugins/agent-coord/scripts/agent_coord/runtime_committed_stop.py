"""Finish Stop under the retained owner lock, using the committed payload's schema."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import sys

from agent_coord import desktop_runtime as runtime


def main(database, descriptor, instance):
    directory = runtime.runtime_directory(database)
    if not os.path.samestat(os.fstat(descriptor), (directory / "owner.lock").stat()):
        raise RuntimeError("Invalid inherited runtime ownership.")
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    runtime._OWNED_DATABASES.add(str(Path(database).resolve()))
    transport_record = directory / "provider-transport/owner.json"
    transport = runtime.read_json(transport_record) if transport_record.exists() else {}
    try:
        runtime.stop_retained_transport(directory, database)
        runtime.clear_stopped_projection(database)
    except (OSError, RuntimeError) as error:
        if transport.get("instance"):
            runtime.record_stop_failure(directory, database, instance, transport["instance"], error)
        raise
    (directory / "discovery.json").unlink(missing_ok=True)
    runtime.atomic_json(directory / "stop-proof.json", {
        "instance": instance, "database": str(Path(database).resolve()),
        "schema": runtime.SCHEMA_VERSION, "protocol": runtime.PROTOCOL_VERSION})


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]), sys.argv[3])
