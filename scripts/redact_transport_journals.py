#!/usr/bin/env python3
"""Replace launch specifications in retired provider transport journals.

Transport owners started before commit 9d7cf957 stored each provider's complete
launch environment, including exported credentials. This command rewrites the
journals of retired owners so that they hold only a digest, and leaves no former
value in free pages, page slack or the write-ahead log. Command receipts, events
and recovery bounds are compared with the original before it is replaced.

The journal of the current owner is never opened for writing: a running process
holds it, and an owner without the fix would write new values into it. Stop that
owner first; its journal is then retired and this command includes it.

The default is a report. Pass --apply to replace journals. Values are never printed.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid

DEFAULT_DIRECTORY = Path.home() / ".local/state/agent-coord/.state.sqlite3.runtime/provider-transport"
SUFFIXES = ("", "-wal", "-shm")
RAW = "specification NOT IN ('') AND specification NOT LIKE 'sha256:%'"
# rowid is included because receipt retirement compares it with a high-water mark.
RETAINED = {
    "channels": "SELECT rowid,channel,pid,state,specification='' FROM channels ORDER BY rowid",
    "commands": "SELECT rowid,* FROM commands ORDER BY rowid",
    "events": "SELECT * FROM events ORDER BY sequence",
    "journal_bounds": "SELECT * FROM journal_bounds",
    "ownership": "SELECT * FROM ownership",
    "sqlite_sequence": "SELECT * FROM sqlite_sequence ORDER BY name",
}


class RedactionRefused(RuntimeError):
    """The journal cannot be replaced with its recovery data proven intact."""


def digest(specification):
    # Identical to provider_transport.content_digest: rows hold its encoding.
    return "sha256:" + hashlib.sha256(specification.encode()).hexdigest()


def fingerprint(db):
    result = {}
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, query in RETAINED.items():
        if table not in tables:
            continue
        content, count = hashlib.sha256(), 0
        for row in db.execute(query):
            content.update(repr(tuple(row)).encode())
            count += 1
        result[table] = (count, content.hexdigest())
    result["schema"] = db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
    return result


def environment_values(db):
    """Variable names by value, long enough to identify; held in memory for one check."""
    values = {}
    for (specification,) in db.execute(f"SELECT specification FROM channels WHERE {RAW}"):
        for name, value in (json.loads(specification).get("env") or {}).items():
            if len(value) >= 16:
                values.setdefault(json.dumps(value)[1:-1].encode(), set()).add(name)
    return values


def open_elsewhere(paths):
    result = subprocess.run(["/usr/sbin/lsof" if sys.platform == "darwin" else "lsof", "-t", "--",
                             *map(str, paths)], capture_output=True, text=True)
    return sorted({int(line) for line in result.stdout.split()} - {os.getpid()})


def redact(journal, *, apply):
    present = [path for path in (journal.with_name(journal.name + s) for s in SUFFIXES) if path.exists()]
    report = {"generation": journal.parent.name, "bytes": sum(path.stat().st_size for path in present)}
    holders = open_elsewhere(present)
    if holders:
        raise RedactionRefused(f"{journal.parent.name} is open in processes {holders}.")
    with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True, timeout=5)) as source:
        report["raw_specifications"] = source.execute(
            f"SELECT count(*) FROM channels WHERE {RAW}").fetchone()[0]
        if not apply:
            return {**report, "status": "reported"}
        before, values = fingerprint(source), environment_values(source)
        with tempfile.TemporaryDirectory(prefix=".redaction-", dir=journal.parent) as name:
            scratch = Path(name)
            os.chmod(scratch, 0o700)
            if shutil.disk_usage(scratch).free < 3 * report["bytes"] + 64 * 1024 * 1024:
                raise RedactionRefused("Insufficient free space for two temporary copies.")
            working, final = scratch / "working.sqlite3", scratch / "transport.sqlite3"
            with closing(sqlite3.connect(working)) as copy:
                os.chmod(working, 0o600)
                source.backup(copy)
                with copy:
                    for rowid, specification in copy.execute(
                            f"SELECT rowid,specification FROM channels WHERE {RAW}").fetchall():
                        copy.execute("UPDATE channels SET specification=? WHERE rowid=?",
                                     (digest(specification), rowid))
                # A new file receives live rows only, without former page contents.
                copy.execute("VACUUM INTO ?", (str(final),))
            os.chmod(final, 0o600)
            with closing(sqlite3.connect(final)) as candidate:
                if candidate.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise RedactionRefused("The rewritten journal failed its integrity check.")
                if fingerprint(candidate) != before:
                    raise RedactionRefused("The rewritten journal does not match the original recovery data.")
            content = final.read_bytes()
            # Provider output may itself contain a value, such as a directory. Name
            # those variables for review; events are recovery data and stay as written.
            report["variables_in_retained_events"] = sorted(
                {name for value, names in values.items() if value in content for name in names})
            with final.open("rb") as stream:
                os.fsync(stream.fileno())
            if open_elsewhere(present) or fingerprint(source) != before:
                raise RedactionRefused("The journal changed during redaction; it was not replaced.")
            source.close()
            # A log left beside the replacement would be applied to it. Fold the
            # log into the original first, so every interruption point is safe.
            with closing(sqlite3.connect(journal, timeout=5)) as original:
                if original.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    raise RedactionRefused("Another connection prevented the final checkpoint.")
            os.replace(final, journal)
            for suffix in SUFFIXES[1:]:
                journal.with_name(journal.name + suffix).unlink(missing_ok=True)
    return {**report, "status": "redacted", "bytes_after": journal.stat().st_size}


def run(directory, *, apply):
    directory = Path(directory)
    owner = directory / "owner.json"
    # An owner holds this lock for its lifetime. Holding it here while no owner
    # runs prevents one from starting during the rewrite.
    with (directory / "owner.lock").open("a") as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            running = False
        except BlockingIOError:
            running = True
        if running and not owner.exists():
            raise RedactionRefused("A transport owner is starting; try again after it is ready.")
        current = str(uuid.UUID(json.loads(owner.read_text())["instance"])) if owner.exists() else None
        results = []
        for journal in sorted((directory / "generations").glob("*/transport.sqlite3")):
            if journal.parent.name == current:
                # owner.json without a running owner is unresolved ownership,
                # which only explicit maintenance may retire.
                results.append({"generation": current, "status": "skipped: current owner"})
                continue
            if not (directory / "retired" / journal.parent.name / "owner.json").exists():
                results.append({"generation": journal.parent.name, "status": "skipped: no retirement record"})
                continue
            try:
                results.append(redact(journal, apply=apply))
            except (RedactionRefused, sqlite3.Error, OSError, ValueError) as error:
                results.append({"generation": journal.parent.name, "status": "refused", "reason": str(error)})
        return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--directory", type=Path, default=DEFAULT_DIRECTORY)
    parser.add_argument("--apply", action="store_true", help="Replace journals; the default only reports.")
    args = parser.parse_args(argv)
    results = run(args.directory, apply=args.apply)
    print(json.dumps(results, indent=2))
    return 1 if any(result["status"] == "refused" for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
