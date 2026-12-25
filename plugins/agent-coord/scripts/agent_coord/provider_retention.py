"""Bounded retention of Antigravity provider state in Ribbon Field's private profile.

``providers/antigravity/profile/antigravity-acp`` otherwise grows with every
conversation and every change to an installed skill:

* ``conversations/<native id>.db`` (with ``-wal``, ``-shm`` and ``.meta``) is
  agy's record of one native session. ``session/resume`` reads it; nothing
  else in Ribbon Field does.
* ``brain/<native id>/`` is that session's working area: the agent's
  ``scratch`` files, uploads, and ``.system_generated`` logs, whose transcript
  tail ``antigravity_checkpoints`` reads right after a native compaction.
  ``.system_generated/subagents/<child>.json`` names the native sessions of
  the session's subagents.
* ``skill-snapshots/<digest>/`` is an immutable copy of one skill source and
  ``skill-snapshots/catalog-<digest>.txt`` names the snapshots one
  conversation was given (``antigravity_skills``).

Rules. A native session is removed only when:

* its Ribbon Field thread is archived, has no running turn, and neither the
  thread nor the session's files changed for ``ARCHIVED_SESSION_RETENTION_DAYS``;
  or no thread maps to it (catalog probes, removed threads, subagents) and its
  files have not changed for ``UNMAPPED_SESSION_RETENTION_DAYS``;
* no process holds its working area or conversation files open; and
* it is not the subagent of a retained session.

The thread's ``antigravity_sessions`` row is marked retired in the same write
that re-checks those conditions, before any file is removed. Reopening a
retired thread starts a new native session whose first prompt says the earlier
provider history was retired and names ``agent-coord activity history``, which
reads the Ribbon Field transcript; no transcript record is removed here.

Transcripts are compressed, not removed. A record file of a conversation
(``turns.full*.jsonl`` and ``turns.compact*.jsonl``) that no save touched for
``TRANSCRIPT_COMPRESSION_DAYS`` is replaced by a losslessly compressed file of
the same name and modification time (``transcript_compression``). The offset
index is unchanged and readers address the same logical bytes; a save restores the plain file first. A directory whose
lease is held, a file being written and a file that changed while it was read
wait for the next run.

A skill snapshot or catalog is removed only when it was not created or used for
``SKILL_SNAPSHOT_RETENTION_DAYS`` and no retained conversation's recorded skill
context or retained catalog names it. Retained conversations are those whose
thread is not archived, has a running turn, or changed within that window. A
running turn without a recorded skill context defers snapshot retention. A
resumed conversation whose skill paths are gone is told the current ones.

A completed submission receipt keeps its input images and the provider's echo of the
turn for one day, then only the evidence of acceptance (``submission_receipts``).
The space returns to the database for reuse; the database file does not shrink.

Every decision fails closed: an unreadable database, process table or open-file
table, or an entry that cannot be measured, removes nothing. Outcomes are written
to the shared retention journal (``artifact_retention``).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import uuid

from . import artifact_retention, submission_receipts
from .antigravity_setup import provider_directory

ARCHIVED_SESSION_RETENTION_DAYS = 14
UNMAPPED_SESSION_RETENTION_DAYS = 7
SKILL_SNAPSHOT_RETENTION_DAYS = 7
TRANSCRIPT_COMPRESSION_DAYS = 7
# The scheduled run stops after this long and continues at its next run.
AUTOMATIC_TRANSCRIPT_SECONDS = 120
AUTOMATIC_RECEIPT_SECONDS = 60
LEFTOVER_RETENTION_SECONDS = 86400
SECONDS_PER_DAY = artifact_retention.SECONDS_PER_DAY
DISCARD_PREFIX = artifact_retention.DISCARD_PREFIX
JOURNAL_NAMES_LIMIT = 20

# Saved in antigravity_sessions.options_json by retention; read by antigravity.
RETIRED_NATIVE_FIELD = "_retired_native"
RETIRED_AT_FIELD = "_retired_at"
RETIREMENT_FIELDS = (RETIRED_NATIVE_FIELD, RETIRED_AT_FIELD)
SKILL_CONTEXT_FIELD = "_skill_context"

CONVERSATION_SUFFIXES = (".db", ".db-wal", ".db-shm", ".meta")
_NATIVE_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_CATALOG = re.compile(r"catalog-[0-9a-f]{64}\.txt")
_SNAPSHOT_REFERENCE = re.compile(r"skill-snapshots/([0-9a-f]{64})(?![0-9a-f])")
# Temporary directories antigravity_skills publishes from; left only by a crash.
_LEFTOVER = re.compile(r"(\.staging-|tmp)[A-Za-z0-9_]+")


# -- Contract with the Antigravity provider -------------------------------------


def retired_native(row, state):
    """The retirement time when retention retired the row's current native session, else None."""
    if row is None or not isinstance(state, dict):
        return None
    native = row["native_session_id"] or row["native_id"]
    if not native or state.get(RETIRED_NATIVE_FIELD) != native:
        return None
    retired_at = state.get(RETIRED_AT_FIELD)
    return float(retired_at) if type(retired_at) in (int, float) else 0.0


def retired_session_notice(thread_id, retired_at):
    when = time.strftime("%Y-%m-%d", time.gmtime(retired_at)) if retired_at else "an earlier date"
    return (f"This is a new Antigravity session for an existing Ribbon Field thread. On {when} Ribbon Field "
            f"removed the thread's earlier Antigravity session after it stayed archived for "
            f"{ARCHIVED_SESSION_RETENTION_DAYS} days, so you have none of its earlier context or files in brain/. "
            f"The thread's transcript is intact: run `agent-coord activity history --thread-id {thread_id}` "
            "to read the earlier conversation before relying on it.")


# -- Locations and safety inputs ---------------------------------------------------


def profile_directory(store) -> Path:
    return provider_directory(store) / "profile" / "antigravity-acp"


def read_open_entries(root) -> list[str]:
    """Paths of entries directly inside ``root`` that a live process holds open or works in.

    ``+d`` lists only the top level, so a working area with many files is not walked.
    """
    try:
        completed = subprocess.run(
            ["lsof", "-n", "-P", "-w", "-F", "n", "+d", str(root)],
            capture_output=True, text=True, errors="replace", timeout=120, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise artifact_retention.RetentionUnavailable("The open-file table could not be read: " + str(error)) from error
    if completed.returncode not in (0, 1) or completed.stderr.strip():
        raise artifact_retention.RetentionUnavailable(
            "The open-file table could not be read: lsof exited " + str(completed.returncode))
    return [line[1:] for line in completed.stdout.splitlines() if line.startswith("n") and len(line) > 1]


def _open_names(open_paths, root) -> set[str]:
    """Top-level entry names under ``root`` that any open path lies within."""
    names = set()
    prefixes = {os.fspath(root).rstrip(os.sep) + os.sep, os.path.realpath(root).rstrip(os.sep) + os.sep}
    for opened in open_paths:
        opened = os.fspath(opened)
        for prefix in prefixes:
            if opened.startswith(prefix):
                names.add(opened[len(prefix):].split(os.sep, 1)[0])
    return names


def _threads(store):
    """Each mapped native session's thread state, read in one query-only scope."""
    with store.reading(), store._connection() as db:
        rows = db.execute(
            """SELECT a.thread_id, a.native_id, a.native_session_id, a.options_json,
                      w.attention, w.updated_at, s.turn_active
               FROM antigravity_sessions a
               LEFT JOIN work_threads w ON w.thread_id = a.thread_id
               LEFT JOIN sessions s ON s.session_id = a.thread_id""").fetchall()
    threads = []
    for row in rows:
        try:
            state = json.loads(row["options_json"]) if row["options_json"] else {}
        except ValueError:
            state = {}
        threads.append({
            "thread_id": row["thread_id"],
            "native_id": row["native_session_id"] or row["native_id"],
            "state": state if isinstance(state, dict) else {},
            "attention": row["attention"],
            "updated_at": row["updated_at"] or 0.0,
            "turn_active": bool(row["turn_active"]),
            "retired": retired_native(row, state if isinstance(state, dict) else {}) is not None,
        })
    return threads


def _measure(paths) -> tuple[int, float]:
    """Apparent bytes and the most recent write that reflects session activity.

    Opening a SQLite database renews its ``-shm`` file and checkpointing it
    leaves an empty ``-wal``; a nightly backup does both to every session, so
    neither counts as activity.
    """
    total, newest = 0, 0.0
    for path in paths:
        if not os.path.lexists(path):
            continue
        size, modified = artifact_retention.measure_tree(path)
        total += size
        name = os.fspath(path)
        if not (name.endswith("-shm") or (name.endswith("-wal") and size == 0)):
            newest = max(newest, modified)
    return total, newest


def _rename_away(path, parent) -> Path | None:
    discarded = Path(parent) / (DISCARD_PREFIX + uuid.uuid4().hex)
    try:
        os.rename(path, discarded)
    except FileNotFoundError:
        return None
    return discarded


def _remove_leftover_discards(*roots) -> None:
    for root in roots:
        try:
            with os.scandir(root) as entries:
                leftovers = [entry.path for entry in entries if entry.name.startswith(DISCARD_PREFIX)]
        except OSError:
            continue
        for leftover in leftovers:
            artifact_retention._remove_tree(leftover)


def _limited(names):
    names = list(names)
    return names[:JOURNAL_NAMES_LIMIT], {"removed_count": len(names)} if len(names) > JOURNAL_NAMES_LIMIT else {}


# -- Native sessions ---------------------------------------------------------------


def plan_sessions(store, *, now=None, open_paths=None) -> dict:
    """Decide, without changing anything, which native sessions may be removed."""
    acp = profile_directory(store)
    brain, conversations = acp / "brain", acp / "conversations"
    now = time.time() if now is None else now
    plan = {"directory": str(acp), "status": "planned", "reason": None, "sessions": [], "removable": [],
            "reclaimable_bytes": 0, "retained_bytes": 0}

    def skipped(reason, status="skipped"):
        plan.update(status=status, reason=reason, removable=[], reclaimable_bytes=0)
        return plan

    if not brain.is_dir() and not conversations.is_dir():
        plan.update(status="absent", reason="No Antigravity sessions exist.")
        return plan
    try:
        threads = _threads(store)
    except Exception as error:
        return skipped("The thread records could not be read: " + str(error), "unavailable")
    try:
        if open_paths is None:
            open_paths = [*(read_open_entries(brain) if brain.is_dir() else []),
                          *(read_open_entries(conversations) if conversations.is_dir() else [])]
        identifiers = set()
        for root in (brain, conversations):
            if root.is_dir():
                for name in os.listdir(root):
                    stem = name.split(".", 1)[0]
                    if _NATIVE_ID.fullmatch(stem) and (root == conversations or name == stem):
                        identifiers.add(stem)
    except artifact_retention.RetentionUnavailable as error:
        return skipped(str(error), "unavailable")
    except OSError as error:
        return skipped("The session directories could not be read: " + str(error), "unavailable")
    opened = _open_names(open_paths, brain) | {name.split(".", 1)[0] for name in _open_names(open_paths, conversations)}

    mapped = {}
    for thread in threads:
        if thread["native_id"]:
            mapped.setdefault(thread["native_id"], thread)
    entries, children = {}, {}
    for native in sorted(identifiers):
        paths = [brain / native, *(conversations / (native + suffix) for suffix in CONVERSATION_SUFFIXES)]
        item = {"native_id": native, "thread_id": None, "kind": "unmapped", "bytes": 0, "last_activity_at": None,
                "decision": "retain", "retained_for": [], "_paths": paths}
        try:
            item["bytes"], newest = _measure(paths)
        except OSError as error:
            newest = now
            item["retained_for"].append("unreadable: " + str(error))
        subagents = brain / native / ".system_generated" / "subagents"
        try:
            children[native] = {path.stem for path in subagents.iterdir() if _NATIVE_ID.fullmatch(path.stem)}
        except FileNotFoundError:
            children[native] = set()
        except OSError as error:
            children[native] = set()
            item["retained_for"].append("unreadable subagent list: " + str(error))
        thread = mapped.get(native)
        last = newest
        if thread is not None and thread["attention"] is not None and not thread["retired"]:
            item.update(thread_id=thread["thread_id"], kind="thread")
            last = max(last, thread["updated_at"])
            window = ARCHIVED_SESSION_RETENTION_DAYS
            if thread["attention"] != "archived":
                item["retained_for"].append("thread is not archived")
            if thread["turn_active"]:
                item["retained_for"].append("turn is running")
        elif thread is not None and thread["retired"]:
            # An earlier run retired the row and was interrupted before removing files.
            item.update(thread_id=thread["thread_id"], kind="retired")
            window = 0
        else:
            window = UNMAPPED_SESSION_RETENTION_DAYS
        item["last_activity_at"] = artifact_retention._iso(last)
        if now - last < window * SECONDS_PER_DAY:
            item["retained_for"].append(f"active within {window} days")
        if native in opened:
            item["retained_for"].append("open in a live process")
        entries[native] = item

    # A retained session keeps its subagents' sessions, transitively.
    pending = [native for native, item in entries.items() if item["retained_for"]]
    while pending:
        parent = pending.pop()
        for child in children.get(parent, ()):
            item = entries.get(child)
            if item is not None and not item["retained_for"]:
                item["retained_for"].append("subagent of a retained session")
                pending.append(child)

    for native, item in entries.items():
        if item["retained_for"]:
            plan["retained_bytes"] += item["bytes"]
        else:
            item["decision"] = "remove"
            plan["removable"].append(native)
            plan["reclaimable_bytes"] += item["bytes"]
        public = {key: value for key, value in item.items() if not key.startswith("_")}
        plan["sessions"].append(public)
    plan["_entries"] = entries
    return plan


def _retire(store, entries, *, now, cutoff) -> set[str]:
    """Mark retired, in one write, each thread whose state still qualifies; return their native IDs."""
    retired = set()
    candidates = [item for item in entries if item["kind"] == "thread"]
    if not candidates:
        return retired
    with store.database_operation("provider_retention.retire_sessions", priority="background"), \
            store._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        for item in candidates:
            row = db.execute(
                """SELECT a.native_id, a.native_session_id, a.options_json, w.attention, w.updated_at, s.turn_active
                   FROM antigravity_sessions a
                   JOIN work_threads w ON w.thread_id = a.thread_id
                   LEFT JOIN sessions s ON s.session_id = a.thread_id
                   WHERE a.thread_id = ?""", (item["thread_id"],)).fetchone()
            if (row is None or (row["native_session_id"] or row["native_id"]) != item["native_id"]
                    or row["attention"] != "archived" or row["turn_active"] or (row["updated_at"] or 0) >= cutoff):
                continue
            try:
                state = json.loads(row["options_json"]) if row["options_json"] else {}
            except ValueError:
                state = {}
            if not isinstance(state, dict):
                state = {}
            state.update({RETIRED_NATIVE_FIELD: item["native_id"], RETIRED_AT_FIELD: now})
            db.execute("UPDATE antigravity_sessions SET options_json = ? WHERE thread_id = ?",
                       (json.dumps(state, sort_keys=True), item["thread_id"]))
            retired.add(item["native_id"])
    return retired


def prune_sessions(store, runtime_directory, *, surface="runtime", now=None, open_paths=None) -> dict:
    """Remove the native sessions a fresh plan marks removable. Idempotent; never raises."""
    now = time.time() if now is None else now
    result = {"status": "skipped", "reason": None, "removed": [], "reclaimed_bytes": 0, "failures": []}

    def finish(status, reason=None, plan=None, journal=True):
        result.update(status=status, reason=reason)
        if plan is not None:
            plan.pop("_entries", None)
            result["plan"] = plan
        if journal:
            names, extra = _limited(result["removed"])
            context = dict(extra, **({"failures": result["failures"][:JOURNAL_NAMES_LIMIT]} if result["failures"] else {}))
            artifact_retention.record_outcome(runtime_directory, surface=surface, operation="antigravity-sessions",
                                              outcome=status, reason=reason, removed=names,
                                              reclaimed_bytes=result["reclaimed_bytes"], context=context, now=now)
        return result

    try:
        acp = profile_directory(store)
        plan = plan_sessions(store, now=now, open_paths=open_paths)
        if plan["status"] == "absent":
            return finish("absent", plan["reason"], plan, journal=False)
        if plan["status"] != "planned":
            return finish(artifact_retention._OUTCOMES.get(plan["status"], plan["status"]), plan["reason"], plan)
        brain, conversations = acp / "brain", acp / "conversations"
        _remove_leftover_discards(brain, conversations)
        entries = [plan["_entries"][native] for native in plan["removable"]]
        retired = _retire(store, entries, now=now, cutoff=now - ARCHIVED_SESSION_RETENTION_DAYS * SECONDS_PER_DAY)
        for item in entries:
            if item["kind"] == "thread" and item["native_id"] not in retired:
                continue  # The thread changed since planning; it keeps its session.
            discarded = []
            try:
                for path in item["_paths"]:
                    moved = _rename_away(path, path.parent)
                    if moved is not None:
                        discarded.append(moved)
            except OSError as error:
                result["failures"].append({"native_id": item["native_id"], "error": str(error)})
            for path in discarded:
                artifact_retention._remove_tree(path)
                if os.path.lexists(path):
                    result["failures"].append({"native_id": item["native_id"],
                                               "error": "Discarded files remain; the next run removes them."})
            if discarded:
                result["removed"].append(item["native_id"])
                result["reclaimed_bytes"] += item["bytes"]
        return finish("failed" if result["failures"] else "completed",
                      "Some sessions could not be removed." if result["failures"] else None, plan)
    except Exception as error:  # Retention must never fail its caller.
        return finish("failed", type(error).__name__ + ": " + str(error))


# -- Skill snapshots ---------------------------------------------------------------


def _context_digests(context, root) -> set[str]:
    digests = set()
    if isinstance(context, dict):
        for key in ("coordination_skill", "catalog"):
            value = context.get(key)
            if isinstance(value, str):
                digests.update(_SNAPSHOT_REFERENCE.findall(value))
    return digests


def plan_skills(store, *, now=None, open_paths=None) -> dict:
    """Decide, without changing anything, which skill snapshots and catalogs may be removed."""
    root = profile_directory(store) / "skill-snapshots"
    now = time.time() if now is None else now
    cutoff = now - SKILL_SNAPSHOT_RETENTION_DAYS * SECONDS_PER_DAY
    plan = {"directory": str(root), "status": "planned", "reason": None, "entries": [], "removable": [],
            "reclaimable_bytes": 0, "retained_bytes": 0}

    def skipped(reason, status="skipped"):
        plan.update(status=status, reason=reason, removable=[], reclaimable_bytes=0)
        return plan

    if not root.is_dir() or root.is_symlink():
        plan.update(status="absent", reason="No skill snapshots exist.")
        return plan
    try:
        threads = _threads(store)
    except Exception as error:
        return skipped("The thread records could not be read: " + str(error), "unavailable")
    protected_contexts = []
    for thread in threads:
        if thread["attention"] is None:
            continue
        live = (thread["attention"] != "archived" or thread["turn_active"]
                or thread["updated_at"] >= cutoff)
        if not live:
            continue
        context = thread["state"].get(SKILL_CONTEXT_FIELD)
        if thread["turn_active"] and not isinstance(context, dict):
            return skipped("A running Antigravity turn has no recorded skill context.")
        if isinstance(context, dict):
            protected_contexts.append(context)
    try:
        if open_paths is None:
            open_paths = read_open_entries(root)
        names = sorted(os.listdir(root))
    except artifact_retention.RetentionUnavailable as error:
        return skipped(str(error), "unavailable")
    except OSError as error:
        return skipped("The snapshot directory could not be read: " + str(error), "unavailable")
    opened = _open_names(open_paths, root)

    protected_catalogs, protected_digests = set(), set()
    for context in protected_contexts:
        protected_digests |= _context_digests(context, root)
        catalog = context.get("catalog")
        if isinstance(catalog, str):
            protected_catalogs.add(os.path.basename(catalog))

    entries = {}
    for name in names:
        kind = ("snapshot" if _DIGEST.fullmatch(name) else "catalog" if _CATALOG.fullmatch(name)
                else "leftover" if _LEFTOVER.fullmatch(name) else None)
        if kind is None:
            continue
        path = root / name
        item = {"name": name, "kind": kind, "bytes": 0, "used_at": None, "decision": "retain", "retained_for": []}
        if path.is_symlink():
            item["retained_for"].append("symbolic link")
        else:
            try:
                item["bytes"], _ = artifact_retention.measure_tree(path)
                used = os.lstat(path).st_mtime  # Renewed on every use; see antigravity_skills.
                item["used_at"] = artifact_retention._iso(used)
                window = LEFTOVER_RETENTION_SECONDS if kind == "leftover" else now - cutoff
                if now - used < window:
                    item["retained_for"].append("used recently")
            except OSError as error:
                item["retained_for"].append("unreadable: " + str(error))
        if name in opened:
            item["retained_for"].append("open in a live process")
        if kind == "catalog" and name in protected_catalogs:
            item["retained_for"].append("given to a retained conversation")
        entries[name] = item

    # A retained catalog keeps every snapshot it names.
    for name, item in entries.items():
        if item["kind"] != "catalog" or not item["retained_for"]:
            continue
        try:
            text = (root / name).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            return skipped("A retained catalog could not be read: " + str(error), "unavailable")
        for line in text.splitlines():
            if line.startswith("Directory: "):
                protected_digests.update(_DIGEST.findall(line))
    for digest in protected_digests:
        item = entries.get(digest)
        if item is not None and item["kind"] == "snapshot":
            item["retained_for"].append("named by a retained conversation")

    for name, item in entries.items():
        if item["retained_for"]:
            plan["retained_bytes"] += item["bytes"]
        else:
            item["decision"] = "remove"
            plan["removable"].append(name)
            plan["reclaimable_bytes"] += item["bytes"]
        plan["entries"].append(item)
    plan["cutoff"] = cutoff
    return plan


def prune_skills(store, runtime_directory, *, surface="runtime", now=None, open_paths=None) -> dict:
    """Remove the snapshots and catalogs a fresh plan marks removable. Idempotent; never raises.

    An entry leaves its name by one rename. When ``antigravity_skills`` renewed
    it meanwhile, it is put back, so a conversation never receives a path that
    this run then removes.
    """
    now = time.time() if now is None else now
    result = {"status": "skipped", "reason": None, "removed": [], "reclaimed_bytes": 0, "failures": []}

    def finish(status, reason=None, plan=None, journal=True):
        result.update(status=status, reason=reason)
        if plan is not None:
            result["plan"] = plan
        if journal:
            names, extra = _limited(result["removed"])
            context = dict(extra, **({"failures": result["failures"][:JOURNAL_NAMES_LIMIT]} if result["failures"] else {}))
            artifact_retention.record_outcome(runtime_directory, surface=surface, operation="antigravity-skills",
                                              outcome=status, reason=reason, removed=names,
                                              reclaimed_bytes=result["reclaimed_bytes"], context=context, now=now)
        return result

    try:
        root = profile_directory(store) / "skill-snapshots"
        plan = plan_skills(store, now=now, open_paths=open_paths)
        if plan["status"] == "absent":
            return finish("absent", plan["reason"], plan, journal=False)
        if plan["status"] != "planned":
            return finish(artifact_retention._OUTCOMES.get(plan["status"], plan["status"]), plan["reason"], plan)
        _remove_leftover_discards(root)
        sizes = {item["name"]: item["bytes"] for item in plan["entries"]}
        kinds = {item["name"]: item["kind"] for item in plan["entries"]}
        for name in plan["removable"]:
            try:
                discarded = _rename_away(root / name, root)
            except OSError as error:
                result["failures"].append({"name": name, "error": str(error)})
                continue
            if discarded is None:
                continue
            if kinds[name] != "leftover" and os.lstat(discarded).st_mtime >= plan["cutoff"]:
                # Used again after planning: restore it unless it was published anew.
                try:
                    os.rename(discarded, root / name)
                    continue
                except OSError:
                    pass
            artifact_retention._remove_tree(discarded)
            result["removed"].append(name)
            result["reclaimed_bytes"] += sizes.get(name, 0)
            if os.path.lexists(discarded):
                result["failures"].append({"name": name, "error": "Discarded files remain; the next run removes them."})
        return finish("failed" if result["failures"] else "completed",
                      "Some snapshots could not be removed." if result["failures"] else None, plan)
    except Exception as error:  # Retention must never fail its caller.
        return finish("failed", type(error).__name__ + ": " + str(error))


# -- Transcripts -------------------------------------------------------------------


def _transcript_summary(report) -> dict:
    keys = ("complete", "directories", "candidate_files", "candidate_bytes", "files", "logical_bytes",
            "allocated_before", "allocated_after", "deferred_directories", "skipped")
    summary = {key: report[key] for key in keys}
    if report.get("reason"):
        summary["reason"] = report["reason"]
    summary["ratio"] = (round(report["logical_bytes"] / max(1, report["allocated_after"]), 2)
                        if report["files"] else None)
    return summary


def plan_transcripts(store, *, now=None) -> dict:
    """Measure the record files compression would consider. Reads only."""
    report = store.transcripts.compress_idle_generations(
        now=now, minimum_age=TRANSCRIPT_COMPRESSION_DAYS * SECONDS_PER_DAY, apply=False)
    return {"status": "planned", "reason": report.get("reason"), "candidate_files": report["candidate_files"],
            "candidate_bytes": report["candidate_bytes"], "reclaimable_bytes": 0,
            "cutoff_days": TRANSCRIPT_COMPRESSION_DAYS}


def compress_transcripts(store, runtime_directory, *, surface="runtime", now=None, deadline=None) -> dict:
    """Compress idle transcript record files. Idempotent; never raises."""
    now = time.time() if now is None else now
    result = {"status": "skipped", "reason": None, "removed": [], "reclaimed_bytes": 0, "failures": []}
    try:
        report = store.transcripts.compress_idle_generations(
            now=now, minimum_age=TRANSCRIPT_COMPRESSION_DAYS * SECONDS_PER_DAY, deadline=deadline)
        result["reclaimed_bytes"] = report["reclaimed_bytes"]
        result["failures"] = report["failures"]
        result["summary"] = _transcript_summary(report)
        status = "failed" if report["failures"] else "completed"
        reason = ("Some files could not be compressed." if report["failures"]
                  else report.get("reason") or (None if report["complete"] else "Stopped at the time limit."))
        if report.get("reason") and not report["failures"]:
            status = "skipped"
        result.update(status=status, reason=reason)
        context = dict(result["summary"], **({"failures": report["failures"][:JOURNAL_NAMES_LIMIT]}
                                             if report["failures"] else {}))
        if report["files"] or report["failures"] or status == "skipped":
            artifact_retention.record_outcome(runtime_directory, surface=surface, operation="transcripts",
                                              outcome=status, reason=reason, removed=[],
                                              reclaimed_bytes=result["reclaimed_bytes"], context=context, now=now)
    except Exception as error:  # Retention must never fail its caller.
        result.update(status="failed", reason=type(error).__name__ + ": " + str(error))
        artifact_retention.record_outcome(runtime_directory, surface=surface, operation="transcripts",
                                          outcome="failed", reason=result["reason"], now=now)
    return result


# -- Submission receipts -----------------------------------------------------------


def plan_receipts(store, *, now=None) -> dict:
    """Measure the receipt content a run would release. Reads only."""
    report = submission_receipts.release_aged_content(store, now=now, apply=False)
    return {"status": "planned", "candidates": report["candidates"], "releasable_bytes": report["released_bytes"],
            "unreadable": report["unreadable"], "reclaimable_bytes": 0}


def release_receipts(store, runtime_directory, *, surface="runtime", now=None, deadline=None) -> dict:
    """Release aged receipt content inside the database. Idempotent; never raises."""
    now = time.time() if now is None else now
    result = {"status": "completed", "reason": None, "removed": [], "reclaimed_bytes": 0, "failures": []}
    try:
        summary = submission_receipts.release_aged_content(store, now=now, deadline=deadline)
        result["summary"] = summary
        if summary["unreadable"]:
            result.update(status="failed", reason="Some receipts could not be read.")
        elif not summary["complete"]:
            result["reason"] = "Stopped at the time limit."
        if summary["receipts"] or summary["unreadable"]:
            artifact_retention.record_outcome(runtime_directory, surface=surface, operation="submission-receipts",
                                              outcome=result["status"], reason=result["reason"], context=summary, now=now)
    except Exception as error:  # Retention must never fail its caller.
        result.update(status="failed", reason=type(error).__name__ + ": " + str(error))
        artifact_retention.record_outcome(runtime_directory, surface=surface, operation="submission-receipts",
                                          outcome="failed", reason=result["reason"], now=now)
    return result


# -- Entry points ------------------------------------------------------------------

TARGETS = ("antigravity-sessions", "antigravity-skills", "submission-receipts", "transcripts")


def inspect(store) -> dict:
    """Report what provider retention would remove. Reads only; writes nothing."""
    sessions = plan_sessions(store)
    sessions.pop("_entries", None)
    skills = plan_skills(store)
    transcripts = plan_transcripts(store)
    return {"antigravity-sessions": sessions, "antigravity-skills": skills, "transcripts": transcripts,
            "submission-receipts": plan_receipts(store),
            "reclaimable_bytes": sessions["reclaimable_bytes"] + skills["reclaimable_bytes"]}


def enforce(store, runtime_directory, *, targets=None, surface="command", now=None, deadline=None,
            receipt_deadline=None) -> dict:
    """Apply provider retention once under the shared retention lock."""
    selected = set(targets) if targets else set(TARGETS)
    report = {"reclaimed_bytes": 0}
    runtime_directory = Path(runtime_directory)
    if not runtime_directory.is_dir():
        return report
    try:
        guard = artifact_retention._exclusive_lock(runtime_directory / "retention.lock")
    except BlockingIOError:
        report["status"] = "skipped"
        report["reason"] = "Another retention run is in progress."
        return report
    try:
        # Sessions first: a retired conversation no longer protects its snapshots.
        if "antigravity-sessions" in selected:
            report["antigravity-sessions"] = prune_sessions(store, runtime_directory, surface=surface, now=now)
            report["reclaimed_bytes"] += report["antigravity-sessions"]["reclaimed_bytes"]
        if "antigravity-skills" in selected:
            report["antigravity-skills"] = prune_skills(store, runtime_directory, surface=surface, now=now)
            report["reclaimed_bytes"] += report["antigravity-skills"]["reclaimed_bytes"]
        if "submission-receipts" in selected:
            report["submission-receipts"] = release_receipts(store, runtime_directory, surface=surface, now=now,
                                                             deadline=receipt_deadline)
        if "transcripts" in selected:
            report["transcripts"] = compress_transcripts(store, runtime_directory, surface=surface, now=now,
                                                         deadline=deadline)
            report["reclaimed_bytes"] += report["transcripts"]["reclaimed_bytes"]
    finally:
        os.close(guard)
    return report


def run_automatic(store, database) -> dict | None:
    """The runtime's scheduled run. Never raises."""
    runtime_directory = artifact_retention.runtime_directory_path(database)
    try:
        started = time.monotonic()
        return enforce(store, runtime_directory, surface="runtime",
                       receipt_deadline=started + AUTOMATIC_RECEIPT_SECONDS,
                       deadline=started + AUTOMATIC_RECEIPT_SECONDS + AUTOMATIC_TRANSCRIPT_SECONDS)
    except Exception as error:
        artifact_retention.record_outcome(runtime_directory, surface="runtime", operation="provider-retention",
                                          outcome="failed", reason=type(error).__name__ + ": " + str(error))
        return None
