"""Bounded retention for superseded runtime payloads and generated diagnostic artifacts.

Two classes of files under the state directory otherwise grow without limit:

* ``<runtime directory>/payloads/<digest>``: one retained copy of the backend
  per activated version.
* ``reports/`` and ``analysis/``: evidence that agents and validation runs
  write beside the database.

Deletion is confined by construction to those locations. Databases, their WAL
and SHM files, the update backup, credentials, transcripts and provider data
are never enumerated here; ``runtime_update.discard_settled_backup`` owns the
update backup and ``provider_retention`` owns Antigravity provider state, both
journaled through ``record_outcome``. Every decision fails closed: when a record is unreadable,
the process table or the open-file table is unavailable, or a backend update
is in progress, nothing is removed and the reason is written to the retention
journal.

A payload is removed only when no runtime record names it, no live process
names it in its command line or environment, it is not among the most recent
superseded payloads, and it was not staged within the last hour.
"""
from __future__ import annotations

from contextlib import suppress
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

RETAINED_PAYLOAD_HISTORY_COUNT = 2
PAYLOAD_MINIMUM_AGE_SECONDS = 3600
MINIMUM_RETENTION_DAYS = 7
SECONDS_PER_DAY = 86400
JOURNAL_NAME = "retention-journal.jsonl"
JOURNAL_MAXIMUM_ENTRIES = 400
JOURNAL_RETAINED_ENTRIES = 200
DISCARD_PREFIX = ".retention-discard-"
PAYLOAD_DISCARD_PREFIX = ".prune-"

# The only directories beside the database that retention may enumerate. A
# policy file adjusts their limits; it cannot name another directory.
DIRECTORY_DEFAULTS = {
    "reports": {"maximum_age_days": 30, "maximum_total_bytes": 512 * 1024 * 1024},
    "analysis": {"maximum_age_days": 30, "maximum_total_bytes": 256 * 1024 * 1024},
}

_PAYLOAD_DIGEST = re.compile(r"[0-9a-f]{64}")
_PAYLOAD_REFERENCE = re.compile(r"payloads/([0-9a-f]{64})(?![0-9a-f])")
_RECORD_FILES = (
    "discovery.json",
    "selected.json",
    "supervisor.json",
    "update.json",
    "update-authorization.json",
    "edge-route.json",
    "runtime-edge/owner.json",
    "provider-transport/owner.json",
)
_REFERENCE_LABELS = {
    ("discovery.json", "payload"): "active coordinator",
    ("supervisor.json", "payload"): "active coordinator",
    ("edge-route.json", "health.payload"): "active coordinator",
    ("supervisor.json", "supervisor_payload"): "active supervisor",
    ("selected.json", "payload"): "selected interface payload",
    ("discovery.json", "pending"): "pending activation",
    ("edge-route.json", "health.pending"): "pending activation",
    ("update.json", "previous"): "rollback pointer",
    ("update.json", "target"): "update target",
    ("discovery.json", "update.previous"): "rollback pointer",
    ("discovery.json", "update.target"): "update target",
}
_ACTIVE_COORDINATOR = "active coordinator"
# A plan that could not read a safety input is a failure of the run, not a deferral.
_OUTCOMES = {"unavailable": "failed"}


class RetentionUnavailable(RuntimeError):
    """A safety input could not be read, so nothing may be removed."""


class RetentionPolicyError(ValueError):
    """The retention policy file is not valid."""


# -- Locations -----------------------------------------------------------------


def state_directory(database) -> Path:
    return Path(database).expanduser().resolve().parent


def runtime_directory_path(database) -> Path:
    """The runtime directory of a database, without creating or changing it."""
    database = Path(database).expanduser().resolve()
    return database.parent / ("." + database.name + ".runtime")


def policy_path(database) -> Path:
    database = Path(database).expanduser().resolve()
    return database.parent / (database.name + ".retention.json")


def journal_path(runtime_directory) -> Path:
    return Path(runtime_directory) / JOURNAL_NAME


# -- Safety inputs -------------------------------------------------------------


def read_process_table() -> str:
    """Every process's identifier, command line and (for this user) environment."""
    if sys.platform.startswith("linux"):
        return _read_proc_table()
    try:
        completed = subprocess.run(
            ["ps", "axwwe", "-o", "pid=,command="],
            capture_output=True, text=True, errors="replace", timeout=20, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RetentionUnavailable("The process table could not be read: " + str(error)) from error
    if completed.returncode != 0 or not completed.stdout.strip():
        raise RetentionUnavailable("The process table could not be read: ps exited " + str(completed.returncode))
    return completed.stdout


def _read_proc_table(root="/proc") -> str:
    lines = []
    try:
        identifiers = [name for name in os.listdir(root) if name.isdigit()]
    except OSError as error:
        raise RetentionUnavailable("The process table could not be read: " + str(error)) from error
    for identifier in identifiers:
        fields = []
        for name in ("cmdline", "environ"):
            # A process can exit between the listing and the read, and another
            # user's environment is not readable; neither can run this user's payload.
            with suppress(OSError):
                with open(os.path.join(root, identifier, name), "rb") as stream:
                    fields.append(stream.read().replace(b"\0", b" ").decode("utf-8", "replace"))
        lines.append(identifier + " " + " ".join(fields))
    if not lines:
        raise RetentionUnavailable("The process table could not be read: no processes are listed.")
    return "\n".join(lines) + "\n"


def read_open_paths(root) -> list[str]:
    """Paths under ``root`` that a live process holds open or uses as its working directory."""
    try:
        completed = subprocess.run(
            ["lsof", "-n", "-P", "-w", "-F", "n", "+D", str(root)],
            capture_output=True, text=True, errors="replace", timeout=120, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RetentionUnavailable("The open-file table could not be read: " + str(error)) from error
    # lsof exits 1 both when nothing under the directory is open and on error;
    # only the former is silent.
    if completed.returncode not in (0, 1) or completed.stderr.strip():
        raise RetentionUnavailable("The open-file table could not be read: lsof exited "
                                   + str(completed.returncode))
    return [line[1:] for line in completed.stdout.splitlines() if line.startswith("n") and len(line) > 1]


def _exclusive_lock(path):
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _iso(timestamp) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()


def measure_tree(path) -> tuple[int, float]:
    """Apparent bytes and the most recent modification time beneath ``path``.

    Symbolic links are measured as links and never followed. An entry that
    cannot be read raises OSError, so its owner is retained.
    """
    status = os.lstat(path)
    total, newest = 0, status.st_mtime
    if not os.path.isdir(path) or os.path.islink(path):
        return status.st_size, newest
    pending = [os.fspath(path)]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                entry_status = entry.stat(follow_symlinks=False)
                newest = max(newest, entry_status.st_mtime)
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                else:
                    total += entry_status.st_size
    return total, newest


def _remove_tree(path) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path, ignore_errors=True)
    else:
        with suppress(FileNotFoundError):
            os.unlink(path)


# -- Journal -------------------------------------------------------------------


def record_outcome(runtime_directory, *, surface, operation, outcome, reason=None, removed=(),
                   reclaimed_bytes=0, context=None, now=None) -> None:
    """Append one bounded, deduplicated entry. Recording never raises."""
    try:
        path = journal_path(runtime_directory)
        entry = {
            "at": _iso(time.time() if now is None else now),
            "surface": surface,
            "operation": operation,
            "outcome": outcome,
            "reason": reason,
            "removed": list(removed),
            "reclaimed_bytes": int(reclaimed_bytes),
            "context": context or {},
            "occurrences": 1,
        }
        entries = read_journal(runtime_directory)
        previous = entries[-1] if entries else None
        identity = ("surface", "operation", "outcome", "reason")
        if (previous and not entry["removed"] and not previous.get("removed")
                and all(previous.get(key) == entry[key] for key in identity)):
            previous["occurrences"] = int(previous.get("occurrences", 1)) + 1
            previous["last_at"] = entry["at"]
            previous["context"] = entry["context"]
        else:
            entries.append(entry)
        if len(entries) > JOURNAL_MAXIMUM_ENTRIES:
            entries = entries[-JOURNAL_RETAINED_ENTRIES:]
        temporary = path.with_name(path.name + "." + uuid.uuid4().hex)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                for item in entries:
                    stream.write(json.dumps(item, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)
    except Exception:  # The journal reports failures; it must never become one.
        return


def read_journal(runtime_directory) -> list[dict]:
    entries = []
    try:
        with journal_path(runtime_directory).open(encoding="utf-8") as stream:
            for line in stream:
                with suppress(ValueError):
                    value = json.loads(line)
                    if isinstance(value, dict):
                        entries.append(value)
    except OSError:
        return []
    return entries


# -- Runtime payloads ----------------------------------------------------------


def _reference_names(value, payloads_directory) -> set[str]:
    """Payload digests that one recorded or supplied value refers to."""
    if isinstance(value, Path):
        value = str(value)
    if not isinstance(value, str) or not value:
        return set()
    names = set(_PAYLOAD_REFERENCE.findall(value))
    if "payloads" in value:
        with suppress(OSError, ValueError):
            resolved = Path(value).resolve()
            for candidate in (resolved, *resolved.parents):
                if candidate.parent == payloads_directory and _PAYLOAD_DIGEST.fullmatch(candidate.name):
                    names.add(candidate.name)
    return names


def _record_references(directory, payloads_directory) -> dict[str, set[str]]:
    """Map each payload digest named by a runtime record to the reasons it is retained."""
    references: dict[str, set[str]] = {}

    def collect(node, record_name, key_path):
        if isinstance(node, dict):
            for key, item in node.items():
                collect(item, record_name, key_path + (str(key),))
        elif isinstance(node, list):
            for item in node:
                collect(item, record_name, key_path)
        elif isinstance(node, str):
            names = _reference_names(node, payloads_directory)
            if names:
                label = _REFERENCE_LABELS.get((record_name, ".".join(key_path)), "runtime record " + record_name)
                for name in names:
                    references.setdefault(name, set()).add(label)

    for record_name in _RECORD_FILES:
        record_file = directory / record_name
        try:
            text = record_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except OSError as error:
            raise RetentionUnavailable("Runtime record " + record_name + " could not be read: " + str(error)) from error
        try:
            collect(json.loads(text), record_name, ())
        except ValueError as error:
            raise RetentionUnavailable("Runtime record " + record_name + " is not valid JSON.") from error
    return references


def _update_in_progress(directory) -> bool:
    from . import runtime_update

    try:
        update = runtime_update.read(directory)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RetentionUnavailable("The backend update record could not be read: " + str(error)) from error
    return bool(update) and update.get("phase") not in runtime_update.TERMINAL


def plan_payload_retention(directory, *, keep_recent=RETAINED_PAYLOAD_HISTORY_COUNT, active_payload=None,
                           extra_protected=(), process_table=None, now=None) -> dict:
    """Decide, without changing anything, which payload directories may be removed.

    ``process_table`` is the text of the process table; ``None`` reads the
    live one. A calling runtime names the payload it serves as
    ``active_payload`` and the others it holds in memory (selected, pending)
    as ``extra_protected``.
    """
    directory = Path(directory).expanduser().resolve()
    payloads_directory = directory / "payloads"
    now = time.time() if now is None else now
    keep_recent = max(RETAINED_PAYLOAD_HISTORY_COUNT, int(keep_recent))
    plan = {"directory": str(payloads_directory), "status": "planned", "reason": None, "keep_recent": keep_recent,
            "payloads": [], "removable": [], "reclaimable_bytes": 0, "retained_bytes": 0}

    def skipped(reason, status="skipped"):
        plan.update(status=status, reason=reason, removable=[], reclaimable_bytes=0)
        return plan

    if not payloads_directory.is_dir() or payloads_directory.is_symlink():
        plan.update(status="absent", reason="No payload directory exists.")
        return plan
    try:
        if _update_in_progress(directory):
            return skipped("A backend update is in progress.")
        reasons = _record_references(directory, payloads_directory)
    except RetentionUnavailable as error:
        return skipped(str(error), "unavailable")
    for name in _reference_names(active_payload, payloads_directory):
        reasons.setdefault(name, set()).add(_ACTIVE_COORDINATOR)
    for item in extra_protected:
        for name in _reference_names(item, payloads_directory):
            reasons.setdefault(name, set()).add("held by the running runtime")

    entries = []
    try:
        for entry in payloads_directory.iterdir():
            if entry.is_symlink() or not entry.is_dir() or not _PAYLOAD_DIGEST.fullmatch(entry.name):
                continue
            entries.append((entry.stat().st_mtime, entry.name, entry))
    except OSError as error:
        return skipped("The payload directory could not be read: " + str(error), "unavailable")
    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    present = {name for _, name, _ in entries}

    # Without one resolvable pointer to a serving, selected or committed
    # payload there is no basis for calling any other payload superseded.
    if not present & set(reasons):
        return skipped("No runtime record identifies a retained payload as active.")

    if process_table is None:
        try:
            process_table = read_process_table()
        except RetentionUnavailable as error:
            return skipped(str(error), "unavailable")
    for name in set(_PAYLOAD_REFERENCE.findall(process_table)):
        reasons.setdefault(name, set()).add("live process")

    superseded = [name for _, name, _ in entries if _ACTIVE_COORDINATOR not in reasons.get(name, ())]
    for name in superseded[:keep_recent]:
        reasons.setdefault(name, set()).add("rollback margin")
    for modified, name, _ in entries:
        if now - modified < PAYLOAD_MINIMUM_AGE_SECONDS:
            reasons.setdefault(name, set()).add("staged within the last hour")

    for modified, name, entry in entries:
        try:
            size, _ = measure_tree(entry)
        except OSError as error:
            size = 0
            reasons.setdefault(name, set()).add("unreadable: " + str(error))
        retained_for = sorted(reasons.get(name, ()))
        decision = "retain" if retained_for else "remove"
        plan["payloads"].append({"digest": name, "bytes": size, "modified_at": _iso(modified),
                                 "decision": decision, "retained_for": retained_for})
        if decision == "remove":
            plan["removable"].append(name)
            plan["reclaimable_bytes"] += size
        else:
            plan["retained_bytes"] += size
    return plan


def prune_payloads(directory, *, keep_recent=RETAINED_PAYLOAD_HISTORY_COUNT, active_payload=None,
                   extra_protected=(), process_table=None, surface="runtime", now=None) -> dict:
    """Remove superseded payload directories. Idempotent; never raises.

    A payload leaves its name by one atomic rename before its files are
    deleted, so an interruption leaves either the intact payload or a discard
    directory that the next run removes.
    """
    directory = Path(directory).expanduser().resolve()
    payloads_directory = directory / "payloads"
    result = {"directory": str(payloads_directory), "status": "skipped", "reason": None,
              "removed": [], "reclaimed_bytes": 0, "failures": []}

    def finish(status, reason=None, plan=None):
        result.update(status=status, reason=reason)
        if plan is not None:
            result["plan"] = plan
        if payloads_directory.is_dir():
            record_outcome(directory, surface=surface, operation="payloads", outcome=status,
                           reason=reason, removed=result["removed"], reclaimed_bytes=result["reclaimed_bytes"],
                           context={"failures": result["failures"]} if result["failures"] else None, now=now)
        return result

    try:
        if not payloads_directory.is_dir() or payloads_directory.is_symlink():
            return finish("absent", "No payload directory exists.")
        try:
            launcher = _exclusive_lock(directory / "launch.lock")
        except BlockingIOError:
            return finish("skipped", "A runtime launch holds the launch lock.")
        try:
            for leftover in payloads_directory.glob(PAYLOAD_DISCARD_PREFIX + "*"):
                shutil.rmtree(leftover, ignore_errors=True)
            plan = plan_payload_retention(directory, keep_recent=keep_recent, active_payload=active_payload,
                                          extra_protected=extra_protected, process_table=process_table, now=now)
            if plan["status"] != "planned":
                return finish(_OUTCOMES.get(plan["status"], plan["status"]), plan["reason"], plan)
            sizes = {item["digest"]: item["bytes"] for item in plan["payloads"]}
            for name in plan["removable"]:
                # A record written since planning takes precedence over the plan.
                if _update_in_progress(directory):
                    result["failures"].append({"digest": name, "error": "A backend update began; removal stopped."})
                    break
                if name in _record_references(directory, payloads_directory):
                    continue
                discarded = payloads_directory / (PAYLOAD_DISCARD_PREFIX + uuid.uuid4().hex)
                try:
                    os.rename(payloads_directory / name, discarded)
                except FileNotFoundError:
                    continue
                except OSError as error:
                    result["failures"].append({"digest": name, "error": str(error)})
                    continue
                shutil.rmtree(discarded, ignore_errors=True)
                result["removed"].append(name)
                result["reclaimed_bytes"] += sizes.get(name, 0)
                if discarded.exists():
                    result["failures"].append({"digest": name, "error": "Discarded files remain; the next run removes them."})
            return finish("failed" if result["failures"] else "completed",
                          "Some payloads could not be removed." if result["failures"] else None, plan)
        finally:
            os.close(launcher)
    except Exception as error:  # Retention must never fail an activation.
        return finish("failed", type(error).__name__ + ": " + str(error))


# -- Diagnostic artifact directories -------------------------------------------


def default_policy() -> dict:
    return {"automatic": False, "minimum_age_days": MINIMUM_RETENTION_DAYS,
            "directories": {name: dict(limits) for name, limits in DIRECTORY_DEFAULTS.items()}}


def validate_policy(value) -> dict:
    """Merge a policy with the defaults, rejecting anything it cannot honor exactly."""
    policy = default_policy()
    if not isinstance(value, dict):
        raise RetentionPolicyError("The retention policy must be a JSON object.")
    unknown = set(value) - {"automatic", "minimum_age_days", "directories"}
    if unknown:
        raise RetentionPolicyError("Unknown retention policy field: " + ", ".join(sorted(unknown)))
    if "automatic" in value:
        if type(value["automatic"]) is not bool:
            raise RetentionPolicyError("automatic must be true or false.")
        policy["automatic"] = value["automatic"]
    if "minimum_age_days" in value:
        minimum = value["minimum_age_days"]
        if type(minimum) not in (int, float) or not minimum >= MINIMUM_RETENTION_DAYS:
            raise RetentionPolicyError(
                "minimum_age_days must be a number of at least " + str(MINIMUM_RETENTION_DAYS) + ".")
        policy["minimum_age_days"] = minimum
    directories = value.get("directories", {})
    if not isinstance(directories, dict):
        raise RetentionPolicyError("directories must be a JSON object.")
    for name, limits in directories.items():
        if name not in DIRECTORY_DEFAULTS:
            raise RetentionPolicyError(
                "Retention applies only to " + ", ".join(sorted(DIRECTORY_DEFAULTS)) + "; " + repr(name) + " is not eligible.")
        if not isinstance(limits, dict) or set(limits) - {"maximum_age_days", "maximum_total_bytes"}:
            raise RetentionPolicyError("Limits for " + name + " are maximum_age_days and maximum_total_bytes.")
        for field, limit in limits.items():
            valid_type = (int,) if field == "maximum_total_bytes" else (int, float)
            if limit is not None and (type(limit) not in valid_type or limit < 0):
                raise RetentionPolicyError(name + "." + field + " must be a non-negative number or null.")
            policy["directories"][name][field] = limit
    return policy


def load_policy(database) -> dict:
    path = policy_path(database)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default_policy()
    except OSError as error:
        raise RetentionPolicyError("The retention policy could not be read: " + str(error)) from error
    try:
        return validate_policy(json.loads(text))
    except ValueError as error:
        if isinstance(error, RetentionPolicyError):
            raise
        raise RetentionPolicyError("The retention policy is not valid JSON.") from error


def save_policy(database, policy) -> dict:
    policy = validate_policy(policy)
    path = policy_path(database)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(policy, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary)
    return policy


def _is_within(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip(os.sep) + os.sep)


def plan_directory_retention(root, *, limits, minimum_age_days=MINIMUM_RETENTION_DAYS, process_table=None,
                             open_paths=None, now=None) -> dict:
    """Decide, without changing anything, which top-level entries of one directory may be removed.

    Each top-level entry is one run and is kept or removed whole. An entry is
    never removable when any file in it was modified within
    ``minimum_age_days``, when a live process names it, holds a file in it open
    or works in it, or when it cannot be read completely.
    """
    root = Path(root)
    now = time.time() if now is None else now
    minimum_age_days = max(MINIMUM_RETENTION_DAYS, minimum_age_days)
    maximum_age_days = limits.get("maximum_age_days")
    maximum_total_bytes = limits.get("maximum_total_bytes")
    plan = {"directory": root.name, "path": str(root), "status": "planned", "reason": None,
            "limits": {"minimum_age_days": minimum_age_days, "maximum_age_days": maximum_age_days,
                       "maximum_total_bytes": maximum_total_bytes},
            "entries": [], "removable": [], "total_bytes": 0, "reclaimable_bytes": 0, "retained_bytes": 0}

    def skipped(reason, status="skipped"):
        plan.update(status=status, reason=reason, removable=[], reclaimable_bytes=0,
                    retained_bytes=plan["total_bytes"])
        return _public(plan)

    try:
        status = os.lstat(root)
    except FileNotFoundError:
        plan.update(status="absent", reason="The directory does not exist.")
        return plan
    except OSError as error:
        return skipped("The directory could not be read: " + str(error), "unavailable")
    if root.is_symlink() or not root.is_dir():
        return skipped("The path is not a directory of its own.")
    if hasattr(os, "getuid") and status.st_uid != os.getuid():
        return skipped("The directory is not owned by this user.")

    measured = []
    try:
        names = sorted(entry.name for entry in os.scandir(root))
    except OSError as error:
        return skipped("The directory could not be read: " + str(error), "unavailable")
    for name in names:
        if name.startswith("."):
            continue
        path = root / name
        item = {"name": name, "bytes": 0, "modified_at": None, "age_days": None,
                "decision": "retain", "retained_for": []}
        if path.is_symlink():
            item["retained_for"].append("symbolic link")
        else:
            try:
                item["bytes"], newest = measure_tree(path)
                item["modified_at"] = _iso(newest)
                item["age_days"] = round((now - newest) / SECONDS_PER_DAY, 2)
                item["_newest"] = newest
            except OSError as error:
                item["retained_for"].append("unreadable: " + str(error))
        measured.append(item)
        plan["total_bytes"] += item["bytes"]
    plan["entries"] = measured

    if process_table is None:
        try:
            process_table = read_process_table()
        except RetentionUnavailable as error:
            return skipped(str(error), "unavailable")
    if open_paths is None:
        try:
            open_paths = read_open_paths(root)
        except RetentionUnavailable as error:
            return skipped(str(error), "unavailable")
    resolved_root = os.path.realpath(root)

    for item in measured:
        if "_newest" not in item:
            continue
        forms = {str(root / item["name"]), os.path.join(resolved_root, item["name"])}
        if now - item["_newest"] < minimum_age_days * SECONDS_PER_DAY:
            item["retained_for"].append("modified within " + format(minimum_age_days, "g") + " days")
        if any(form in process_table for form in forms):
            item["retained_for"].append("named by a live process")
        if any(_is_within(os.fspath(opened), form) for opened in open_paths for form in forms):
            item["retained_for"].append("open in a live process")

    eligible = sorted((item for item in measured if not item["retained_for"]),
                      key=lambda item: (item["_newest"], item["name"]))
    remaining = plan["total_bytes"]
    for item in eligible:
        beyond_age = maximum_age_days is not None and now - item["_newest"] > maximum_age_days * SECONDS_PER_DAY
        beyond_size = maximum_total_bytes is not None and remaining > maximum_total_bytes
        if not beyond_age and not beyond_size:
            continue
        item["decision"] = "remove"
        item["removed_for"] = "older than the age limit" if beyond_age else "total size exceeds the limit"
        remaining -= item["bytes"]
        plan["removable"].append(item["name"])
        plan["reclaimable_bytes"] += item["bytes"]
    for item in measured:
        if item["decision"] == "retain" and not item["retained_for"]:
            item["retained_for"].append("within the limits")
    plan["retained_bytes"] = remaining
    return _public(plan)


def _public(plan):
    for item in plan["entries"]:
        item.pop("_newest", None)
    return plan


def enforce_directory_retention(root, runtime_directory, *, limits, minimum_age_days=MINIMUM_RETENTION_DAYS,
                                process_table=None, open_paths=None, surface="runtime", now=None) -> dict:
    """Remove the entries a fresh plan marks removable. Idempotent; never raises."""
    root = Path(root)
    runtime_directory = Path(runtime_directory)
    operation = root.name
    result = {"directory": operation, "path": str(root), "status": "skipped", "reason": None,
              "removed": [], "reclaimed_bytes": 0, "failures": []}

    def finish(status, reason=None, plan=None, journal=True):
        result.update(status=status, reason=reason)
        if plan is not None:
            result["plan"] = plan
        if journal:
            record_outcome(runtime_directory, surface=surface, operation=operation, outcome=status,
                           reason=reason, removed=result["removed"], reclaimed_bytes=result["reclaimed_bytes"],
                           context={"failures": result["failures"]} if result["failures"] else None, now=now)
        return result

    try:
        if not runtime_directory.is_dir():
            return finish("skipped", "The runtime directory does not exist.", journal=False)
        try:
            guard = _exclusive_lock(runtime_directory / "retention.lock")
        except BlockingIOError:
            return finish("skipped", "Another retention run is in progress.")
        try:
            plan = plan_directory_retention(root, limits=limits, minimum_age_days=minimum_age_days,
                                            process_table=process_table, open_paths=open_paths, now=now)
            if plan["status"] == "absent":
                return finish("absent", plan["reason"], plan, journal=False)
            if plan["status"] != "planned":
                return finish(_OUTCOMES.get(plan["status"], plan["status"]), plan["reason"], plan)
            with os.scandir(root) as entries:
                leftovers = [entry.path for entry in entries if entry.name.startswith(DISCARD_PREFIX)]
            for leftover in leftovers:
                _remove_tree(leftover)
            sizes = {item["name"]: item["bytes"] for item in plan["entries"]}
            for name in plan["removable"]:
                discarded = root / (DISCARD_PREFIX + uuid.uuid4().hex)
                try:
                    os.rename(root / name, discarded)
                except FileNotFoundError:
                    continue
                except OSError as error:
                    result["failures"].append({"name": name, "error": str(error)})
                    continue
                _remove_tree(discarded)
                result["removed"].append(name)
                result["reclaimed_bytes"] += sizes.get(name, 0)
                if os.path.lexists(discarded):
                    result["failures"].append({"name": name, "error": "Discarded files remain; the next run removes them."})
            return finish("failed" if result["failures"] else "completed",
                          "Some entries could not be removed." if result["failures"] else None, plan)
        finally:
            os.close(guard)
    except Exception as error:  # Retention must never fail its caller.
        return finish("failed", type(error).__name__ + ": " + str(error))


# -- Entry points --------------------------------------------------------------


def inspect(database, *, process_table=None, now=None) -> dict:
    """Report what retention would remove. Reads only; writes nothing."""
    runtime_directory = runtime_directory_path(database)
    report = {"dry_run": True, "state_directory": str(state_directory(database)),
              "policy_path": str(policy_path(database)), "journal_path": str(journal_path(runtime_directory)),
              "policy": None, "policy_error": None, "directories": {}}
    if process_table is None:
        try:
            process_table = read_process_table()
        except RetentionUnavailable:
            process_table = None  # Each plan reports the failure itself.
    report["payloads"] = plan_payload_retention(runtime_directory, process_table=process_table, now=now)
    try:
        policy = load_policy(database)
    except RetentionPolicyError as error:
        report["policy_error"] = str(error)
        policy = default_policy()
    report["policy"] = policy
    for name, limits in policy["directories"].items():
        report["directories"][name] = plan_directory_retention(
            state_directory(database) / name, limits=limits, minimum_age_days=policy["minimum_age_days"],
            process_table=process_table, now=now)
    report["reclaimable_bytes"] = report["payloads"]["reclaimable_bytes"] + sum(
        plan["reclaimable_bytes"] for plan in report["directories"].values())
    report["recent_failures"] = [entry for entry in read_journal(runtime_directory)
                                 if entry.get("outcome") == "failed"][-10:]
    return report


def enforce(database, *, targets=None, active_payload=None, extra_protected=(), surface="command",
            automatic=False, now=None) -> dict:
    """Apply retention once. ``targets`` limits the run to named classes.

    An automatic run always prunes payloads and touches ``reports/`` and
    ``analysis/`` only when the policy enables automatic enforcement.
    """
    runtime_directory = runtime_directory_path(database)
    selected = set(targets) if targets else {"payloads", *DIRECTORY_DEFAULTS}
    report = {"dry_run": False, "state_directory": str(state_directory(database)),
              "policy_path": str(policy_path(database)), "journal_path": str(journal_path(runtime_directory)),
              "policy": None, "policy_error": None, "directories": {}, "reclaimed_bytes": 0}
    try:
        process_table = read_process_table()
    except RetentionUnavailable:
        process_table = None  # Each operation records the failure itself.
    if "payloads" in selected:
        report["payloads"] = prune_payloads(runtime_directory, active_payload=active_payload,
                                            extra_protected=extra_protected, process_table=process_table,
                                            surface=surface, now=now)
        report["reclaimed_bytes"] += report["payloads"]["reclaimed_bytes"]
    try:
        policy = load_policy(database)
    except RetentionPolicyError as error:
        report["policy_error"] = str(error)
        if selected & set(DIRECTORY_DEFAULTS) and runtime_directory.is_dir():
            record_outcome(runtime_directory, surface=surface, operation="policy", outcome="failed",
                           reason=str(error), now=now)
        return report
    report["policy"] = policy
    if automatic and not policy["automatic"]:
        return report
    for name, limits in policy["directories"].items():
        if name in selected:
            outcome = enforce_directory_retention(
                state_directory(database) / name, runtime_directory, limits=limits,
                minimum_age_days=policy["minimum_age_days"], process_table=process_table, surface=surface, now=now)
            report["directories"][name] = outcome
            report["reclaimed_bytes"] += outcome["reclaimed_bytes"]
    return report


def run_automatic(database, *, active_payload=None, extra_protected=()) -> dict | None:
    """The runtime's scheduled run. Never raises."""
    try:
        return enforce(database, active_payload=active_payload, extra_protected=extra_protected,
                       surface="runtime", automatic=True)
    except Exception as error:
        record_outcome(runtime_directory_path(database), surface="runtime", operation="retention",
                       outcome="failed", reason=type(error).__name__ + ": " + str(error))
        return None
