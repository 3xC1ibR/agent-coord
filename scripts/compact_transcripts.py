#!/usr/bin/env python3
"""Reclaim superseded transcript records without interrupting readers or writers."""
import argparse
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from contextlib import closing

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))
from agent_coord.store import default_database_path
from agent_coord.transcript_store import maintenance_candidates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=default_database_path())
    parser.add_argument("--thread", action="append", help="Limit collection to this thread (repeatable)")
    parser.add_argument("--include-active", action="store_true", help="Also compact currently active threads")
    args = parser.parse_args()
    if not args.database.is_file():
        parser.error("Database does not exist")
    database = args.database.resolve()
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        ids = args.thread or [row[0] for row in db.execute(
            "SELECT thread_id FROM thread_turns UNION SELECT thread_id FROM transcript_heads ORDER BY thread_id")]
    if not args.thread:
        ids = list(maintenance_candidates(database, set(ids)))
    launcher = Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts/agent-coord"
    reclaimed = threads = 0
    for offset in range(0, len(ids), 16):
        command = [str(launcher), "--db", str(database), "transcript-compact"]
        if args.include_active:
            command.append("--include-active")
        for tid in ids[offset:offset + 16]:
            command.extend(["--thread", tid])
        result = json.loads(subprocess.check_output(command))
        reclaimed += result["unlinked_allocated_bytes"]
        threads += result["threads_examined"]
    print(json.dumps({"threads_examined": threads, "unlinked_allocated_bytes": reclaimed}))


if __name__ == "__main__":
    main()
