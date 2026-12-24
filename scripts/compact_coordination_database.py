#!/usr/bin/env python3
"""Remove deleted content from the coordination database of a stopped runtime.

Coordinators without the launch-digest change saved each provider's launch
environment, including exported credentials, in coordinator_commands until the
launch settled. SQLite keeps deleted content in free pages and page slack. This
command rebuilds the database from its live rows only, verifies the rebuilt copy,
writes it back through SQLite, and empties the write-ahead log.

It requires a full stop (Stop Work and Quit) and holds the runtime owner lock, so
no runtime can start during the rebuild. A running runtime is never touched.

The default is a report. Pass --apply to rebuild. Values are never printed.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord import runtime_update
from agent_coord.desktop_runtime import lock_file, owner_available, runtime_directory
from agent_coord.store import default_database_path

RESERVE_BYTES = 512 * 1024 * 1024
CHECKPOINT_SECONDS = 15


class CompactionRefused(RuntimeError):
    """The database cannot be rebuilt safely now; nothing was replaced."""


def contents(db):
    """Schema, and per table the row count and row identities. Several queues order by rowid."""
    schema = db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    ordinary = [name for _, name, kind, _, without_rowid, _ in db.execute("PRAGMA table_list")
                if kind == "table" and not without_rowid and not name.startswith("sqlite_schema")
                and name != "sqlite_temp_schema"]
    quoted = {name: '"' + name.replace('"', '""') + '"' for name in ordinary}
    return schema, {name: tuple(db.execute(
        f"SELECT count(*), total(rowid), max(rowid) FROM {quoted[name]}").fetchone()) for name in sorted(ordinary)}


def raw_launches(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='coordinator_commands'").fetchone():
        return 0
    return db.execute("""SELECT count(*) FROM coordinator_commands WHERE operation='open'
        AND value_json != '{}' AND value_json NOT LIKE '{"specification": "sha256:%'""").fetchone()[0]


def size(database):
    return sum(path.stat().st_size for path in (database, Path(str(database) + "-wal")) if path.exists())


def rebuild(database):
    required = 3 * size(database) + RESERVE_BYTES
    if shutil.disk_usage(database.parent).free < required:
        raise CompactionRefused(f"The rebuild needs {required} bytes of free space.")
    with tempfile.TemporaryDirectory(prefix=".compaction-", dir=database.parent) as name:
        rebuilt = Path(name) / "state.sqlite3"
        with closing(sqlite3.connect(database, timeout=10)) as live:
            if raw_launches(live):
                raise CompactionRefused("An unsettled launch from an earlier version is still recorded. "
                                        "Complete Stop Work and Quit first.")
            before = contents(live)
            # VACUUM INTO copies live rows with their rowids into a new file.
            live.execute("VACUUM INTO ?", (str(rebuilt),))
            os.chmod(rebuilt, 0o600)
            with closing(sqlite3.connect(rebuilt)) as candidate:
                if candidate.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise CompactionRefused("The rebuilt copy failed its integrity check.")
                if contents(candidate) != before:
                    raise CompactionRefused("The rebuilt copy does not match the original.")
                # One transaction on the original file: an interruption leaves
                # either version complete, and other handles stay valid.
                candidate.backup(live)
            if contents(live) != before:
                raise CompactionRefused("The database does not match its verified copy; inspect it before starting.")
            deadline = time.monotonic() + CHECKPOINT_SECONDS
            while live.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                if time.monotonic() >= deadline:
                    raise CompactionRefused("The database was rebuilt, but another process kept its former log "
                                            "open. Close that process and run this command again.")
                time.sleep(.1)


def run(database, *, apply):
    database = Path(database).expanduser().resolve()
    if not database.exists():
        raise CompactionRefused("The coordination database does not exist.")
    directory = runtime_directory(database)
    report = {"database": str(database), "bytes": size(database)}
    transport = directory / "provider-transport"
    if not apply:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            report.update(free_pages=db.execute("PRAGMA freelist_count").fetchone()[0],
                          raw_launches=raw_launches(db))
        return {**report, "status": "reported", "runtime_stopped": owner_available(directory)
                and (not transport.exists() or owner_available(transport)),
                "rollback_snapshot": (directory / "update-backup.sqlite3").exists()}
    held = []
    try:
        for path in (directory / "owner.lock", *([transport / "owner.lock"] if transport.exists() else [])):
            try:
                held.append(lock_file(path))
            except BlockingIOError as error:
                raise CompactionRefused("The runtime or its providers are still running. Use Stop Work and Quit first.") from error
        started = time.monotonic()
        rebuild(database)
        # The runtime is stopped and its lock is held, so a settled update's
        # snapshot has no remaining reader and need not age first.
        snapshot = runtime_update.discard_settled_backup(
            directory, now=time.time() + runtime_update.BACKUP_RETENTION_SECONDS)
        return {**report, "status": "compacted", "bytes_after": size(database),
                "seconds": round(time.monotonic() - started, 1), "rollback_snapshot": snapshot["status"],
                **({"rollback_snapshot_reason": snapshot["reason"]} if snapshot["status"] == "retained" else {})}
    finally:
        for descriptor in held:
            os.close(descriptor)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", type=Path, default=None)
    parser.add_argument("--apply", action="store_true", help="Rebuild the database; the default only reports.")
    args = parser.parse_args(argv)
    try:
        result = run(args.database or default_database_path(), apply=args.apply)
    except (CompactionRefused, sqlite3.Error, OSError) as error:
        result = {"status": "refused", "reason": str(error)}
    print(json.dumps(result, indent=2))
    return result["status"] == "refused"


if __name__ == "__main__":
    raise SystemExit(main())
