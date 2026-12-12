"""Read-only discovery and transcript projection of provider-native subagents.

Codex, Claude Code and Antigravity each spawn subagents whose conversations
exist only in the provider's own files. This module lists the subagents of
given parent conversations and projects one subagent transcript into the
normalized conversation format of Ribbon Field.

Provider files are never written, locked or modified. A live provider appends
to them while they are read, so a missing, corrupt or partially written file
or record is skipped rather than reported.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .store import CoordinationError

# A subagent whose transcript changed within this interval can be running.
RUNNING_SECONDS = 900.0
# Claude Code and Antigravity record no turn boundary, so a shorter interval applies.
RECENT_ACTIVITY_SECONDS = 120.0

TASK_CHARACTERS = 2_000
NAME_CHARACTERS = 80
TEXT_CHARACTERS = 200_000
TAIL_BYTES = 256 * 1024
EXTENDED_TAIL_BYTES = 4 * 1024 * 1024
HEAD_BYTES = 1024 * 1024
MAXIMUM_LINE_BYTES = 64 * 1024 * 1024
MAXIMUM_MESSAGE_FILE_BYTES = 4 * 1024 * 1024
MAXIMUM_METADATA_FILE_BYTES = 1024 * 1024
CACHE_ENTRIES = 4_096
DATABASE_TIMEOUT_SECONDS = 0.5
DATABASE_PARAMETER_BATCH = 500
DECOMPRESSION_SECONDS = 60.0
INVENTORY_DEPTH = 6

COMPRESSED_TRANSCRIPT_UNREADABLE = "This archived transcript is compressed and cannot be read on this Mac."
TRANSCRIPT_UNAVAILABLE = "This subagent transcript is no longer available."
TRANSCRIPT_UNREADABLE = "This subagent transcript cannot be read."
UNRESOLVED_CALL_REASON = "The transcript records no result for this call."

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_ROLLOUT_NAME = re.compile(
    r"rollout-.+-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl(\.zst)?")
_CLAUDE_AGENT_FILE = re.compile(r"agent-([A-Za-z0-9_-]{1,128})(\.jsonl|\.meta\.json)")
_FRACTION = re.compile(r"(\.\d{6})\d+")
_EXIT_CODE = re.compile(r"(?:Process exited with code|Command exited with code|Exit code:?) (-?\d+)")
_STEP_TIMING = re.compile(r"\ACreated At: [^\n]*\n(?:Completed At: [^\n]*\n)?")
_CODEX_ENVELOPE = re.compile(
    r"\AMessage Type: (?P<kind>[^\n]*)\nTask name: (?P<task>[^\n]*)\nSender: (?P<sender>[^\n]*)\nPayload:\n?(?P<body>.*)\Z",
    re.DOTALL)
_ANTIGRAVITY_MESSAGE = re.compile(
    r"\[Message\] timestamp=\S+ sender=(?P<sender>\S+) priority=\S+ content=(?P<body>.*)\Z", re.DOTALL)
_ANTIGRAVITY_REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.DOTALL)
_FORK_PREAMBLE = re.compile(r"\A\s*<fork-boilerplate>.*?</fork-boilerplate>\s*", re.DOTALL)

_CODEX_TURN_STARTS = frozenset({"task_started", "turn_started"})
_CODEX_TURN_COMPLETIONS = frozenset({"task_complete", "turn_complete"})
_CODEX_TURN_ABORTS = frozenset({"turn_aborted"})
_CODEX_SHELL_FUNCTIONS = frozenset({"exec_command", "shell", "shell_command", "local_shell", "container.exec"})
# Context that Codex injects with the user role; it is not an instruction.
_CODEX_CONTEXT_PREFIXES = (
    "# AGENTS.md", "<environment_context>", "<INSTRUCTIONS>", "<user_instructions>",
    "<permissions instructions>", "<skill>", "<turn_aborted>")
_CODEX_ENCRYPTED_NOTE = "[Codex stores the text of this message encrypted; it cannot be displayed.]"
_CODEX_THREAD_COLUMNS = (
    "id", "rollout_path", "created_at", "updated_at", "created_at_ms", "updated_at_ms", "source", "cwd",
    "archived", "first_user_message", "agent_nickname", "agent_role", "agent_path", "model")
_CLAUDE_COORDINATOR_PREFIX = "The coordinator sent a message while you were working:"
_CLAUDE_INTERRUPTION_PREFIX = "[Request interrupted by user"
_ANTIGRAVITY_SPAWN_TOOL = "invoke_subagent"


@dataclass(frozen=True)
class NativeSubagent:
    provider: str
    native_id: str
    parent_native_id: str
    name: str
    role: str | None
    task: str
    cwd: str | None
    model: str | None
    transcript_path: str | None
    created_at: float | None
    updated_at: float | None
    running: bool
    exited: bool


class _BoundedCache:
    """A least-recently-used mapping with a fixed capacity; safe across threads."""

    def __init__(self, capacity):
        self.capacity = capacity
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            if key not in self.entries:
                return None
            self.entries.move_to_end(key)
            return self.entries[key]

    def put(self, key, value):
        with self.lock:
            self.entries[key] = value
            self.entries.move_to_end(key)
            while len(self.entries) > self.capacity:
                self.entries.popitem(last=False)

    def clear(self):
        with self.lock:
            self.entries.clear()

    def __len__(self):
        with self.lock:
            return len(self.entries)


# Antigravity message file path -> ((modification time, size), spawn record or None).
_MESSAGE_CACHE = _BoundedCache(CACHE_ENTRIES)
# (kind, transcript path) -> (inode, facts read from the beginning of the transcript).
_HEAD_CACHE = _BoundedCache(CACHE_ENTRIES)


def reset_caches():
    """Discard every cached provider record."""
    _MESSAGE_CACHE.clear()
    _HEAD_CACHE.clear()


# ---------------------------------------------------------------------------
# Shared primitives
# ---------------------------------------------------------------------------

def _identifier(value):
    """Return the canonical form of a UUID string, or None."""
    if isinstance(value, str) and _UUID.fullmatch(value.strip()):
        return value.strip().lower()
    return None


def _members(values):
    """Return the members of a caller's identifier argument as a list."""
    if values is None:
        return []
    if isinstance(values, str):
        return [values]
    try:
        return list(values)
    except TypeError:
        return []


def _identifiers(values):
    return {identifier for identifier in map(_identifier, _members(values)) if identifier}


def _clock(now):
    return time.time() if now is None else float(now)


def _epoch(value):
    """Convert an ISO-8601 timestamp or a number of seconds to epoch seconds."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    if not isinstance(value, str) or not value:
        return None
    text = _FRACTION.sub(r"\1", value.strip())
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _bounded(text, limit=TEXT_CHARACTERS):
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n[Text shortened: {len(text) - limit:,} characters omitted]"


def _bounded_value(value, depth=0):
    """Bound every string inside a decoded JSON value."""
    if isinstance(value, str):
        return _bounded(value)
    if depth >= 8:
        return value if isinstance(value, (int, float, bool, type(None))) else _bounded(str(value))
    if isinstance(value, dict):
        return {str(key): _bounded_value(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        return [_bounded_value(item, depth + 1) for item in value]
    return value


def _text(value):
    return value if isinstance(value, str) else ""


def _summary_line(text, limit=NAME_CHARACTERS):
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def _file_status(path):
    """Return the status of a regular file that is not a symbolic link, or None."""
    try:
        status = os.lstat(path)
    except (OSError, ValueError):
        return None
    return status if stat.S_ISREG(status.st_mode) else None


def _is_directory(path):
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except (OSError, ValueError):
        return False


def _entries(directory):
    try:
        with os.scandir(directory) as iterator:
            return list(iterator)
    except OSError:
        return []


def _record(line):
    """Decode one transcript line; only JSON objects are records."""
    try:
        value = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _lines(stream, limit=None, maximum_line=MAXIMUM_LINE_BYTES):
    """Yield lines of a binary stream, discarding any line over the maximum.

    With a limit, reading stops once that many bytes are consumed, and a line
    that the limit cuts short is not yielded.
    """
    consumed = 0
    while limit is None or consumed < limit:
        allowance = maximum_line if limit is None else min(maximum_line, limit - consumed)
        line = stream.readline(allowance + 1)
        if not line:
            return
        consumed += len(line)
        if len(line) > allowance and not line.endswith(b"\n"):
            if limit is not None and consumed >= limit:
                return
            while True:
                remainder = stream.readline(maximum_line)
                consumed += len(remainder)
                if not remainder or remainder.endswith(b"\n"):
                    break
            continue
        yield line


def _read_file(path, maximum):
    """Return the content of a small regular file, or None."""
    status = _file_status(path)
    if status is None or status.st_size > maximum:
        return None
    try:
        with open(path, "rb") as stream:
            return stream.read(maximum + 1)
    except OSError:
        return None


def _read_json_object(path, maximum):
    content = _read_file(path, maximum)
    return _record(content) if content is not None else None


def _tail_lines(path, size):
    """Return (lines within the last `size` bytes, whether the file begins earlier)."""
    try:
        with open(path, "rb") as stream:
            length = os.fstat(stream.fileno()).st_size
            offset = max(0, length - size)
            stream.seek(offset)
            content = stream.read(size)
    except OSError:
        return [], False
    lines = content.split(b"\n")
    if offset:
        lines = lines[1:]
    return lines, offset > 0


def _head_facts(kind, path, status, reader):
    """Return facts read from the beginning of a transcript, cached once final."""
    key = (kind, str(path))
    cached = _HEAD_CACHE.get(key)
    if cached is not None and cached[0] == status.st_ino:
        return cached[1]
    try:
        with open(path, "rb") as stream:
            facts, final = reader(stream)
    except OSError:
        return reader(None)[0]
    # The beginning of an append-only transcript does not change once it has
    # supplied every fact or exceeds the portion that is read.
    if final or status.st_size >= HEAD_BYTES:
        _HEAD_CACHE.put(key, (status.st_ino, facts))
    return facts


# ---------------------------------------------------------------------------
# Codex
# ---------------------------------------------------------------------------

def _codex_home(home):
    if home is not None:
        return Path(home)
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def _open_database(path):
    """Open a provider database for reading only; return None when it cannot be read."""
    if _file_status(path) is None:
        return None
    try:
        location = Path(path).resolve().as_uri()
    except (OSError, ValueError):
        return None
    # A database in a directory this process cannot write, or one whose journal
    # cannot be inspected, opens only when declared immutable.
    for query in ("?mode=ro", "?mode=ro&immutable=1"):
        connection = None
        try:
            connection = sqlite3.connect(location + query, uri=True, timeout=DATABASE_TIMEOUT_SECONDS)
            connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            return connection
        except sqlite3.Error:
            if connection is not None:
                connection.close()
    return None


def _table_columns(connection, table):
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _batches(values):
    values = list(values)
    for start in range(0, len(values), DATABASE_PARAMETER_BATCH):
        yield values[start:start + DATABASE_PARAMETER_BATCH]


def _spawn_details(source):
    """Return the `thread_spawn` object of a thread's `source` JSON, or {}."""
    if not isinstance(source, str) or "thread_spawn" not in source:
        return {}
    value = _record(source)
    subagent = value.get("subagent") if value else None
    details = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    return details if isinstance(details, dict) else {}


def _codex_relations(home, parents=None, child=None):
    """Return [(parent id, child id, thread row)] from the Codex state database.

    `parents` restricts the result to those parents; `child` to that one child.
    """
    connection = _open_database(home / "state_5.sqlite")
    if connection is None:
        return []
    try:
        present = _table_columns(connection, "threads")
        columns = [column for column in _CODEX_THREAD_COLUMNS if column in present]
        select = f"SELECT {', '.join(columns)} FROM threads" if "id" in columns else None
        parent_of = {}
        edges = None
        if {"parent_thread_id", "child_thread_id"} <= _table_columns(connection, "thread_spawn_edges"):
            edges = "SELECT parent_thread_id, child_thread_id FROM thread_spawn_edges"
            if child is not None:
                rows = connection.execute(edges + " WHERE child_thread_id = ?", (child,)).fetchall()
            elif parents is not None:
                rows = [row for batch in _batches(sorted(parents)) for row in connection.execute(
                    f"{edges} WHERE parent_thread_id IN ({', '.join('?' * len(batch))})", batch)]
            else:
                rows = connection.execute(edges).fetchall()
            parent_of = {row[1]: row[0] for row in rows if isinstance(row[0], str) and isinstance(row[1], str)}
        threads = {}
        if select:
            wanted = set(parent_of) | ({child} if child is not None else set())
            for batch in _batches(sorted(wanted)):
                for row in connection.execute(f"{select} WHERE id IN ({', '.join('?' * len(batch))})", batch):
                    threads[row[0]] = dict(zip(columns, row))
            # A child without an edge row still names its parent in `source`.
            if "source" in columns and child is None:
                named = {}
                for row in connection.execute(select + " WHERE source LIKE '%thread_spawn%'"):
                    thread = dict(zip(columns, row))
                    if not isinstance(thread["id"], str) or thread["id"] in parent_of:
                        continue
                    parent = _spawn_details(thread["source"]).get("parent_thread_id")
                    if isinstance(parent, str) and parent and (parents is None or parent in parents):
                        named[thread["id"]] = (parent, thread)
                if edges and parents is not None:
                    # The edge table prevails: an edge to a parent that was not requested excludes the child.
                    for batch in _batches(sorted(named)):
                        for row in connection.execute(
                                f"{edges} WHERE child_thread_id IN ({', '.join('?' * len(batch))})", batch):
                            named.pop(row[1], None)
                for identifier, (parent, thread) in named.items():
                    parent_of[identifier] = parent
                    threads[identifier] = thread
            elif child is not None and child not in parent_of and child in threads:
                parent = _spawn_details(threads[child].get("source")).get("parent_thread_id")
                if isinstance(parent, str) and parent:
                    parent_of[child] = parent
        return [(parent, identifier, threads.get(identifier, {})) for identifier, parent in parent_of.items()]
    except sqlite3.Error:
        return []
    finally:
        connection.close()


class _RolloutInventory:
    """Rollout files of one Codex home by thread identifier, listed on first use."""

    FOLDERS = ("sessions", "archived_sessions")

    def __init__(self, home):
        self.home = home
        self.paths = None

    def find(self, identifier):
        if self.paths is None:
            self.paths = {}
            for order, folder in enumerate(self.FOLDERS):
                self._list(os.path.join(self.home, folder), order, 0)
        found = self.paths.get(identifier)
        return found[1] if found else None

    def _list(self, directory, order, depth):
        for entry in _entries(directory):
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < INVENTORY_DEPTH:
                        self._list(entry.path, order, depth + 1)
                    continue
                match = _ROLLOUT_NAME.fullmatch(entry.name)
                if not match or not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            # An uncompressed transcript is preferred, then the live folder.
            preference = (bool(match.group(2)), order)
            known = self.paths.get(match.group(1))
            if known is None or preference < known[0]:
                self.paths[match.group(1)] = (preference, entry.path)


def _codex_transcript(home, identifier, recorded, inventory):
    """Resolve the rollout file of a thread; the recorded path can be stale."""
    if isinstance(recorded, str) and os.path.isabs(recorded):
        if _file_status(recorded) is not None:
            return recorded
        # Archival moves the rollout and later compresses it under the same name.
        uncompressed = recorded[:-4] if recorded.endswith(".zst") else recorded
        name = os.path.basename(uncompressed)
        if _ROLLOUT_NAME.fullmatch(name):
            for candidate in (os.path.join(home, "archived_sessions", name),
                              os.path.join(home, "archived_sessions", name + ".zst"),
                              uncompressed, uncompressed + ".zst"):
                if _file_status(candidate) is not None:
                    return candidate
    canonical = _identifier(identifier)
    return inventory.find(canonical) if canonical else None


def _codex_turn_in_progress(path):
    """Report whether the last turn boundary near the end of a rollout is a start."""
    lines, earlier = _tail_lines(path, TAIL_BYTES)
    for line in reversed(lines):
        if b'"event_msg"' not in line:
            continue
        record = _record(line)
        if not record or record.get("type") != "event_msg" or not isinstance(record.get("payload"), dict):
            continue
        kind = record["payload"].get("type")
        if kind in _CODEX_TURN_STARTS:
            return True
        if kind in _CODEX_TURN_COMPLETIONS or kind in _CODEX_TURN_ABORTS:
            return False
    # A completion is among the last records of a rollout. When the portion
    # read holds no boundary, the preceding one began a turn still in progress.
    return earlier


def _codex_user_text(payload):
    """Return the instruction text of a user message without injected context."""
    content = payload.get("content")
    if isinstance(content, str):
        content = [{"type": "input_text", "text": content}]
    if not isinstance(content, list):
        return ""
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    kinds = metadata.get("content_item_kinds") if isinstance(metadata, dict) else None
    if not isinstance(kinds, list) or len(kinds) != len(content):
        kinds = [None] * len(content)
    parts = []
    for part, kind in zip(content, kinds):
        if not isinstance(part, dict):
            continue
        if part.get("type") in {"input_image", "image", "local_image"}:
            parts.append("[Image]")
            continue
        text = _text(part.get("text"))
        if not text.strip() or text.lstrip().startswith(_CODEX_CONTEXT_PREFIXES):
            continue
        if isinstance(kind, str) and kind != "unknown" and not kind.startswith("user."):
            continue
        parts.append(text)
    return "\n".join(parts).strip()


def _codex_agent_message(payload):
    """Return (kind, task name, sender, readable text, encrypted) of an inter-agent message."""
    readable, encrypted = [], False
    content = payload.get("content")
    for part in content if isinstance(content, list) else []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "encrypted_content":
            encrypted = True
        elif isinstance(part.get("text"), str):
            readable.append(part["text"])
    text = "\n".join(readable)
    envelope = _CODEX_ENVELOPE.match(text)
    if not envelope:
        return "", "", _text(payload.get("author")), text.strip(), encrypted
    return (envelope["kind"].strip(), envelope["task"].strip(),
            envelope["sender"].strip() or _text(payload.get("author")), envelope["body"].strip(), encrypted)


def _codex_agent_path(payload):
    """Return the agent path that a `session_meta` payload assigns to its thread."""
    source = payload.get("source")
    subagent = source.get("subagent") if isinstance(source, dict) else None
    details = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    path = details.get("agent_path") if isinstance(details, dict) else None
    return path if isinstance(path, str) and path else _text(payload.get("agent_path")) or None


def _codex_first_instruction(stream):
    """Return (first readable instruction in the rollout, whether the result is final)."""
    if stream is None:
        return "", False
    agent_path = None
    for line in _lines(stream, limit=HEAD_BYTES, maximum_line=HEAD_BYTES):
        if not line.endswith(b"\n"):
            break
        record = _record(line)
        payload = record.get("payload") if record else None
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if record.get("type") == "session_meta" and agent_path is None:
            agent_path = _codex_agent_path(payload)
        elif record.get("type") == "response_item" and kind == "message" and payload.get("role") == "user":
            text = _codex_user_text(payload)
            if text:
                return text[:TASK_CHARACTERS], True
        elif record.get("type") == "response_item" and kind == "agent_message":
            if agent_path and payload.get("author") == agent_path:
                continue
            # The first instruction is final even when its text is encrypted.
            return _codex_agent_message(payload)[3][:TASK_CHARACTERS], True
        elif record.get("type") == "event_msg" and kind == "user_message":
            text = _text(payload.get("message")).strip()
            if text and not text.lstrip().startswith(_CODEX_CONTEXT_PREFIXES):
                return text[:TASK_CHARACTERS], True
    return "", False


def _last_segment(path):
    return path.rstrip("/").rsplit("/", 1)[-1] if isinstance(path, str) else ""


def _codex_subagent(home, parent, identifier, thread, now, inventory):
    details = _spawn_details(thread.get("source"))
    segment = _last_segment(thread.get("agent_path") or details.get("agent_path"))
    nickname = _text(thread.get("agent_nickname") or details.get("agent_nickname")).strip()
    role = _text(thread.get("agent_role") or details.get("agent_role")).strip() or (segment if nickname else "")
    transcript = _codex_transcript(home, identifier, thread.get("rollout_path"), inventory)
    status = _file_status(transcript) if transcript else None
    if status is None:
        transcript = None
    compressed = bool(transcript) and transcript.endswith(".zst")
    exited = bool(thread.get("archived")) or transcript is None or "archived_sessions" in Path(transcript).parts

    def recorded_time(milliseconds, seconds):
        value = thread.get(milliseconds)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return value / 1000.0
        return _epoch(thread.get(seconds))

    # An archived subagent is never running and takes its task from the database alone.
    running = (not exited and not compressed and abs(now - status.st_mtime) <= RUNNING_SECONDS
               and _codex_turn_in_progress(transcript))
    task = _text(thread.get("first_user_message")).strip()[:TASK_CHARACTERS]
    if not task and not exited and not compressed:
        task = _head_facts("codex-instruction", transcript, status, _codex_first_instruction)
    return NativeSubagent(
        provider="codex", native_id=identifier, parent_native_id=parent, name=nickname or segment,
        role=role or None, task=task,
        cwd=thread.get("cwd") if isinstance(thread.get("cwd"), str) and thread.get("cwd") else None,
        model=thread.get("model") if isinstance(thread.get("model"), str) and thread.get("model") else None,
        transcript_path=transcript,
        created_at=recorded_time("created_at_ms", "created_at"),
        updated_at=recorded_time("updated_at_ms", "updated_at") or (status.st_mtime if status else None),
        running=running, exited=exited)


def _ordered(subagents):
    return sorted(subagents, key=lambda subagent: (subagent.created_at or 0, subagent.native_id))


def _requested(values):
    """Return the set of non-empty identifiers in a caller's argument."""
    return {value.strip() for value in _members(values) if isinstance(value, str) and value.strip()}


def codex_subagents(parent_native_ids=None, *, home=None, now=None):
    """List the Codex subagents spawned by the given threads, or by any thread when None."""
    parents = None if parent_native_ids is None else _requested(parent_native_ids)
    if parents is not None and not parents:
        return []
    home, now = _codex_home(home), _clock(now)
    inventory = _RolloutInventory(home)
    return _ordered(_codex_subagent(home, parent, identifier, thread, now, inventory)
                    for parent, identifier, thread in _codex_relations(home, parents=parents))


def codex_subagent(native_id, *, home=None, now=None):
    """Return the Codex subagent that has the given thread identifier, or None."""
    if not isinstance(native_id, str) or not native_id.strip():
        return None
    home = _codex_home(home)
    for parent, identifier, thread in _codex_relations(home, child=native_id.strip()):
        return _codex_subagent(home, parent, identifier, thread, _clock(now), _RolloutInventory(home))
    return None


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------

def _claude_configuration(config_directory):
    if config_directory is not None:
        return Path(config_directory)
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _claude_text(content, *, tool_results=False):
    """Join the text of a Claude message content, or of a tool result content."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif block.get("type") == "image":
            parts.append("[Image]")
        elif tool_results and block.get("type") == "tool_reference" and isinstance(block.get("tool_name"), str):
            parts.append(block["tool_name"])
    return "\n".join(parts)


def _claude_instruction(record):
    """Return the instruction text that a Claude `user` record carries, or ''."""
    if record.get("isCompactSummary"):
        return ""
    message = record.get("message")
    text = _claude_text(message.get("content") if isinstance(message, dict) else None)
    if record.get("isMeta") and not text.startswith(_CLAUDE_COORDINATOR_PREFIX):
        return ""
    if text.startswith(_CLAUDE_INTERRUPTION_PREFIX):
        return ""
    return _FORK_PREAMBLE.sub("", text).strip()


def _claude_head(stream):
    """Return ({created_at, task, cwd, model}, whether every fact was found)."""
    facts = {"created_at": None, "task": None, "cwd": None, "model": None}
    if stream is None:
        return facts, False
    for line in _lines(stream, limit=HEAD_BYTES, maximum_line=HEAD_BYTES):
        if not line.endswith(b"\n"):
            break
        record = _record(line)
        if not record:
            continue
        if facts["created_at"] is None:
            facts["created_at"] = _epoch(record.get("timestamp"))
        if facts["cwd"] is None and isinstance(record.get("cwd"), str) and record["cwd"]:
            facts["cwd"] = record["cwd"]
        message = record.get("message") if isinstance(record.get("message"), dict) else {}
        if record.get("type") == "user" and facts["task"] is None:
            text = _claude_instruction(record)
            if text:
                facts["task"] = text[:TASK_CHARACTERS]
        elif record.get("type") == "assistant" and facts["model"] is None:
            model = message.get("model")
            if isinstance(model, str) and model and not model.startswith("<"):
                facts["model"] = model
        if all(value is not None for value in facts.values()):
            return facts, True
    return facts, False


def _claude_last_stop_reason(path):
    """Return the stop reason of the last assistant record near the end of a transcript."""
    lines, _ = _tail_lines(path, TAIL_BYTES)
    for line in reversed(lines):
        if b'"assistant"' not in line:
            continue
        record = _record(line)
        if record and record.get("type") == "assistant":
            message = record.get("message")
            return message.get("stop_reason") if isinstance(message, dict) else None
    return None


def claude_subagents(parent_native_id, *, config_directory=None, now=None):
    """List the subagents of one Claude Code session."""
    session = _identifier(parent_native_id)
    if session is None:
        return []
    now = _clock(now)
    subagents = []
    for project in _entries(_claude_configuration(config_directory) / "projects"):
        try:
            if not project.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        session_folder = os.path.join(project.path, session)
        folder = os.path.join(session_folder, "subagents")
        if not _is_directory(session_folder) or not _is_directory(folder):
            continue
        files = {}
        for entry in _entries(folder):
            match = _CLAUDE_AGENT_FILE.fullmatch(entry.name)
            if match and _file_status(entry.path) is not None:
                files.setdefault(match.group(1), {})[match.group(2)] = entry.path
        for identifier, paths in files.items():
            metadata = _read_json_object(paths[".meta.json"], MAXIMUM_METADATA_FILE_BYTES) if ".meta.json" in paths else None
            metadata = metadata or {}
            agent_type = _text(metadata.get("agentType")).strip()
            transcript = paths.get(".jsonl")
            status = _file_status(transcript) if transcript else None
            facts = _head_facts("claude-head", transcript, status, _claude_head) if status else _claude_head(None)[0]
            running = (status is not None and abs(now - status.st_mtime) <= RECENT_ACTIVITY_SECONDS
                       and _claude_last_stop_reason(transcript) != "end_turn")
            subagents.append(NativeSubagent(
                provider="claude", native_id=identifier, parent_native_id=session,
                name=_text(metadata.get("description")).strip() or agent_type, role=agent_type or None,
                task=facts["task"] or "", cwd=facts["cwd"], model=facts["model"],
                transcript_path=transcript if status else None, created_at=facts["created_at"],
                updated_at=status.st_mtime if status else None, running=running, exited=status is None))
    return _ordered(subagents)


# ---------------------------------------------------------------------------
# Antigravity
# ---------------------------------------------------------------------------

def _antigravity_root(root):
    return Path(root) if root is not None else Path.home() / ".gemini" / "antigravity-cli" / "brain"


def _read_message_file(path):
    """Return the content of one Antigravity message file, or None."""
    return _read_file(path, MAXIMUM_MESSAGE_FILE_BYTES)


def _spawn_record(content):
    """Return (parent, recipient, task, role, timestamp) when a message spawns a subagent."""
    message = _record(content) if content is not None else None
    if not message:
        return None
    metadata = message.get("sourceMetadata")
    tool = metadata.get("tool") if isinstance(metadata, dict) else None
    call = tool.get("toolCall") if isinstance(tool, dict) else None
    if not isinstance(call, dict) or call.get("name") != _ANTIGRAVITY_SPAWN_TOOL:
        return None
    parent = _identifier(message.get("sender")) or _identifier(tool.get("conversationId"))
    recipient = _identifier(message.get("recipient"))
    if not parent or not recipient:
        return None
    arguments = _record(call.get("argumentsJson")) if isinstance(call.get("argumentsJson"), str) else None
    arguments = arguments or {}
    task = _text(message.get("content")).strip() or _text(arguments.get("Prompt")).strip()
    role = next((arguments[key].strip() for key in ("Role", "TypeName")
                 if isinstance(arguments.get(key), str) and arguments[key].strip()), None)
    return parent, recipient, task[:TASK_CHARACTERS], role, _epoch(message.get("timestamp"))


def _antigravity_spawn(folder):
    """Return the earliest message that spawned the conversation in `folder`, or None."""
    spawn = None
    for entry in _entries(os.path.join(folder.path, ".system_generated", "messages")):
        if not entry.name.endswith(".json"):
            continue
        status = _file_status(entry.path)
        if status is None:
            continue
        revision = (status.st_mtime_ns, status.st_size)
        cached = _MESSAGE_CACHE.get(entry.path)
        if cached is not None and cached[0] == revision:
            record = cached[1]
        else:
            record = _spawn_record(_read_message_file(entry.path))
            _MESSAGE_CACHE.put(entry.path, (revision, record))
        if record and record[1] == folder.name and (spawn is None or (record[4] or 0) < (spawn[4] or 0)):
            spawn = record
    return spawn


def _antigravity_transcript(folder):
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        path = os.path.join(folder, ".system_generated", "logs", name)
        status = _file_status(path)
        if status is not None:
            return path, status
    return None, None


def _antigravity_head(stream):
    """Return ({model}, whether it was found) from the first planner response."""
    if stream is not None:
        for line in _lines(stream, limit=HEAD_BYTES, maximum_line=HEAD_BYTES):
            record = _record(line) if line.endswith(b"\n") else None
            if record and isinstance(record.get("model"), str) and record["model"]:
                return {"model": record["model"]}, True
    return {"model": None}, False


def _antigravity_last_step(path):
    """Return the last complete step of a transcript, or None when none is readable."""
    for size in (TAIL_BYTES, EXTENDED_TAIL_BYTES):
        lines, earlier = _tail_lines(path, size)
        for line in reversed(lines):
            record = _record(line) if line.strip() else None
            if record:
                return record
        if not earlier:
            break
    return None


def antigravity_subagents(parent_native_ids, *, root=None, now=None):
    """List the Antigravity subagents invoked by the given conversations."""
    parents = _identifiers(parent_native_ids)
    if not parents:
        return []
    now = _clock(now)
    subagents = []
    for folder in _entries(_antigravity_root(root)):
        try:
            if not _identifier(folder.name) or not folder.is_dir(follow_symlinks=False):
                continue
        except OSError:
            continue
        if not _is_directory(os.path.join(folder.path, ".system_generated", "messages")):
            continue
        spawn = _antigravity_spawn(folder)
        if spawn is None or spawn[0] not in parents:
            continue
        parent, _, task, role, created_at = spawn
        transcript, status = _antigravity_transcript(folder.path)
        running = False
        model = None
        if status is not None:
            model = _head_facts("antigravity-head", transcript, status, _antigravity_head)["model"]
            if abs(now - status.st_mtime) <= RECENT_ACTIVITY_SECONDS:
                step = _antigravity_last_step(transcript)
                running = step is None or step.get("status") != "DONE"
        subagents.append(NativeSubagent(
            provider="antigravity", native_id=folder.name, parent_native_id=parent, name=_summary_line(task),
            role=role, task=task, cwd=None, model=model, transcript_path=transcript, created_at=created_at,
            updated_at=status.st_mtime if status else None, running=running, exited=status is None))
    return _ordered(subagents)


# ---------------------------------------------------------------------------
# Transcript projection
# ---------------------------------------------------------------------------

class _Projection:
    """Accumulates the turns of one transcript; identifiers follow record order."""

    def __init__(self):
        self.turns = []
        self.current = None
        # Turns opened by a boundary record of the provider, by turn identifier.
        self.bounded = set()
        self.activity = {}

    def begin_turn(self, at=None, *, bounded=False):
        turn = {"id": f"turn-{len(self.turns)}", "status": "inProgress", "items": []}
        if at is not None:
            turn["startedAt"] = at
        if bounded:
            self.bounded.add(turn["id"])
        self.turns.append(turn)
        self.current = turn
        return turn

    def instruction_turn(self, at=None):
        """Return the turn for an instruction; one that has begun work is not reused."""
        turn = self.current
        if turn is None or (turn["id"] not in self.bounded
                            and any(item["type"] != "userMessage" for item in turn["items"])):
            return self.begin_turn(at)
        return turn

    def end_turn(self, status, at=None, turn=None):
        turn = turn or self.current
        if turn is None:
            return
        turn["status"] = status
        if at is not None:
            turn["completedAt"] = at
        if turn is self.current:
            self.current = None

    def add(self, kind, at=None, turn=None, **fields):
        turn = turn or self.current or (self.turns[-1] if self.turns else self.begin_turn(at))
        item = {"id": f"{turn['id']}-item-{len(turn['items'])}", "type": kind, **fields}
        if at is not None:
            item["timelineAt"] = at
            self.activity[turn["id"]] = at
        turn["items"].append(item)
        return item

    def instruction(self, text, at=None):
        return self.add("userMessage", at, self.instruction_turn(at),
                        content=[{"type": "text", "text": _bounded(text)}])

    def command(self, command, at=None, **fields):
        return self.add("commandExecution", at, command=_bounded(command), aggregatedOutput="",
                        status="inProgress", exitCode=None, **fields)

    def tool(self, name, arguments, at=None):
        return self.add("mcpToolCall", at, tool=name, arguments=_bounded_value(arguments),
                        status="inProgress", result=None)

    @staticmethod
    def resolve(item, text, *, failed=False, exit_code=None, status=None):
        """Record the result of a command or tool call on its item."""
        if item["type"] == "commandExecution":
            item["aggregatedOutput"] = _bounded(text)
            item["exitCode"] = exit_code
            failed = failed or exit_code not in (None, 0)
        else:
            item["result"] = _bounded(text)
        item["status"] = status or ("failed" if failed else "completed")

    def final_status(self, turn):
        """Return the status of the last turn when the provider recorded no ending."""
        return "inProgress" if turn["id"] in self.bounded else "completed"

    def result(self):
        for index, turn in enumerate(self.turns):
            if turn["status"] == "inProgress":
                turn["status"] = self.final_status(turn) if index == len(self.turns) - 1 else "completed"
                if turn["status"] != "inProgress" and "completedAt" not in turn and turn["id"] in self.activity:
                    turn["completedAt"] = self.activity[turn["id"]]
            if turn["status"] == "inProgress":
                continue
            for item in turn["items"]:
                if item.get("status") == "inProgress":
                    item["status"] = "unknown"
                    item["statusReason"] = UNRESOLVED_CALL_REASON
        return self.turns


def _arguments(value):
    """Decode the arguments of a tool call into an object."""
    if isinstance(value, str):
        decoded = _record(value) if value.lstrip().startswith("{") else None
        return decoded if decoded is not None else {"input": value}
    return value if isinstance(value, dict) else {}


def _command_text(command):
    if isinstance(command, str):
        return command
    if isinstance(command, list) and all(isinstance(part, str) for part in command):
        if len(command) == 3 and command[1] in {"-lc", "-c"}:
            return command[2]
        return shlex.join(command)
    return ""


def _exit_code(text):
    match = _EXIT_CODE.search(text[:4_000])
    return int(match.group(1)) if match else None


class _CodexProjection(_Projection):
    def __init__(self):
        super().__init__()
        self.calls = {}
        self.native_turns = {}
        self.agent_path = None

    def accept(self, record):
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return
        at = _epoch(record.get("timestamp"))
        kind = record.get("type")
        if kind == "session_meta" and self.agent_path is None:
            self.agent_path = _codex_agent_path(payload)
        elif kind == "event_msg":
            self.boundary(payload, at)
        elif kind == "response_item":
            self.response(payload, at)
        elif kind == "compacted":
            self.add("contextCompaction", at)

    def boundary(self, payload, at):
        kind = payload.get("type")
        native = payload.get("turn_id") if isinstance(payload.get("turn_id"), str) else None
        if kind in _CODEX_TURN_STARTS:
            turn = self.begin_turn(_epoch(payload.get("started_at")) or at, bounded=True)
            if native:
                self.native_turns[native] = turn
        elif kind in _CODEX_TURN_COMPLETIONS or kind in _CODEX_TURN_ABORTS:
            turn = self.native_turns.get(native) or self.current
            status = "interrupted" if kind in _CODEX_TURN_ABORTS else "completed"
            self.end_turn(status, _epoch(payload.get("completed_at")) or at, turn)

    def response(self, payload, at):
        kind = payload.get("type")
        identifier = payload.get("call_id") or payload.get("id")
        if kind == "message":
            if payload.get("role") == "user":
                text = _codex_user_text(payload)
                if text:
                    self.instruction(text, at)
            elif payload.get("role") == "assistant":
                content = payload.get("content")
                text = "".join(_text(part.get("text")) for part in content if isinstance(part, dict)
                               ) if isinstance(content, list) else _text(content)
                if text.strip():
                    self.add("agentMessage", at, text=_bounded(text))
        elif kind == "agent_message":
            self.agent_message(payload, at)
        elif kind == "reasoning":
            summary = [_bounded(part["text"]) for field in ("summary", "content")
                       for part in (payload.get(field) if isinstance(payload.get(field), list) else [])
                       if isinstance(part, dict) and isinstance(part.get("text"), str) and part["text"].strip()]
            if summary:
                self.add("reasoning", at, summary=summary)
        elif kind == "function_call":
            arguments = _arguments(payload.get("arguments"))
            name = _text(payload.get("name")) or "tool"
            command = _command_text(arguments.get("cmd") or arguments.get("command")) if name in _CODEX_SHELL_FUNCTIONS else ""
            if command:
                directory = arguments.get("workdir") or arguments.get("cwd")
                item = self.command(command, at, **({"cwd": directory} if isinstance(directory, str) else {}))
            else:
                item = self.tool(name, arguments, at)
            self.calls[identifier] = item
        elif kind == "custom_tool_call":
            self.calls[identifier] = self.tool(_text(payload.get("name")) or "tool", {"input": _text(payload.get("input"))}, at)
        elif kind == "local_shell_call":
            action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
            directory = action.get("working_directory")
            self.calls[identifier] = self.command(
                _command_text(action.get("command")), at, **({"cwd": directory} if isinstance(directory, str) else {}))
        elif kind == "web_search_call":
            action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
            item = self.tool("web_search", action, at)
            item["status"] = "failed" if payload.get("status") == "failed" else "completed"
        elif kind in {"function_call_output", "custom_tool_call_output"}:
            item = self.calls.get(identifier)
            if item is not None:
                text, exit_code, succeeded = self.output(payload.get("output"))
                if item["type"] == "commandExecution" and exit_code is None:
                    exit_code = _exit_code(text)
                self.resolve(item, text, failed=succeeded is False, exit_code=exit_code)

    def agent_message(self, payload, at):
        # A message that this agent sent is already shown as its tool call.
        if self.agent_path and payload.get("author") == self.agent_path:
            return
        kind, task, sender, body, encrypted = _codex_agent_message(payload)
        if not body and encrypted:
            body = _CODEX_ENCRYPTED_NOTE
        title = {"NEW_TASK": "Task", "FINAL_ANSWER": "Final answer"}.get(kind, "Message")
        if kind == "NEW_TASK" and task:
            title = f"{title} {task}"
        heading = f"{title} from {sender}" if sender else title
        self.instruction(f"{heading}:\n\n{body}" if body else heading, at)

    @classmethod
    def output(cls, value):
        """Return (text, exit code, success) of a call output in any recorded form."""
        if isinstance(value, dict):
            text, exit_code, _ = cls.output(value.get("content") if "content" in value else value.get("output"))
            metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
            code = metadata.get("exit_code")
            succeeded = value.get("success") if isinstance(value.get("success"), bool) else None
            return text, code if isinstance(code, int) and not isinstance(code, bool) else exit_code, succeeded
        if isinstance(value, list):
            parts = []
            for part in value:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(part["text"])
                elif isinstance(part, dict) and part.get("type") in {"input_image", "image"}:
                    parts.append("[Image]")
            return "\n".join(parts), None, None
        if isinstance(value, str):
            if value.startswith("{") and '"output"' in value[:TEXT_CHARACTERS]:
                decoded = _record(value)
                if decoded is not None and isinstance(decoded.get("output"), str):
                    return cls.output(decoded)
            return value, None, None
        return "", None, None


class _ClaudeProjection(_Projection):
    def __init__(self):
        super().__init__()
        self.calls = {}
        self.finished = False

    def accept(self, record):
        kind = record.get("type")
        at = _epoch(record.get("timestamp"))
        message = record.get("message") if isinstance(record.get("message"), dict) else {}
        content = message.get("content")
        if kind == "system" and record.get("subtype") == "compact_boundary":
            self.add("contextCompaction", at)
        elif kind == "user":
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    self.tool_result(block)
            text = _claude_text(content)
            if text.startswith(_CLAUDE_INTERRUPTION_PREFIX) and not record.get("isMeta"):
                self.end_turn("interrupted", at, self.turns[-1] if self.turns else None)
                return
            instruction = _claude_instruction(record)
            if instruction:
                self.finish_turn()
                self.add("userMessage", at, self.begin_turn(at), content=[{"type": "text", "text": _bounded(instruction)}])
        elif kind == "assistant":
            turn = self.current or (self.turns[-1] if self.turns else self.begin_turn(at))
            if turn["status"] == "completed":
                # Work that follows a final message continues the same turn.
                turn["status"] = "inProgress"
                turn.pop("completedAt", None)
                self.current = turn
            for block in content if isinstance(content, list) else []:
                if isinstance(block, dict):
                    self.block(block, at)
            if record.get("isApiErrorMessage"):
                self.end_turn("failed", at, turn)
            elif message.get("stop_reason") == "end_turn":
                self.end_turn("completed", at, turn)

    def finish_turn(self):
        """Close the open turn before another instruction begins the next one."""
        if self.current is not None:
            self.end_turn("completed", self.activity.get(self.current["id"]))

    def block(self, block, at):
        kind = block.get("type")
        if kind == "text" and _text(block.get("text")).strip():
            self.add("agentMessage", at, text=_bounded(block["text"]))
        elif kind == "thinking" and _text(block.get("thinking")).strip():
            self.add("reasoning", at, summary=[_bounded(block["thinking"])])
        elif kind == "tool_use":
            arguments = block.get("input") if isinstance(block.get("input"), dict) else {}
            if block.get("name") == "Bash" and isinstance(arguments.get("command"), str):
                item = self.command(arguments["command"], at)
            else:
                item = self.tool(_text(block.get("name")) or "tool", arguments, at)
            self.calls[block.get("id")] = item

    def tool_result(self, block):
        item = self.calls.get(block.get("tool_use_id"))
        if item is None:
            return
        text = _claude_text(block.get("content"), tool_results=True)
        failed = bool(block.get("is_error"))
        exit_code = _exit_code(text[:64]) if failed and text.startswith("Exit code") else None
        self.resolve(item, text, failed=failed, exit_code=exit_code)

    def final_status(self, turn):
        # A subagent ends with a final message whose stop reason is `end_turn`;
        # a turn without one is unfinished.
        return "inProgress"


class _AntigravityProjection(_Projection):
    def __init__(self):
        super().__init__()
        self.pending = deque()
        self.parent = None
        self.instructed = False
        self.last_status = None

    def accept(self, record):
        kind = record.get("type")
        at = _epoch(record.get("created_at"))
        content = _text(record.get("content"))
        self.last_status = record.get("status")
        if kind == "USER_INPUT":
            request = _ANTIGRAVITY_REQUEST.search(content)
            text = (request.group(1) if request else content).strip()
            if text:
                self.begin_instruction(text, at)
        elif kind == "SYSTEM_MESSAGE":
            self.system_message(content, at)
        elif kind == "CHECKPOINT":
            self.add("contextCompaction", at)
        elif kind == "PLANNER_RESPONSE":
            self.pending.clear()
            if _text(record.get("thinking")).strip():
                self.add("reasoning", at, summary=[_bounded(record["thinking"].strip())])
            if content.strip():
                self.add("agentMessage", at, text=_bounded(content))
            for call in record.get("tool_calls") if isinstance(record.get("tool_calls"), list) else []:
                if not isinstance(call, dict):
                    continue
                arguments = call.get("args") if isinstance(call.get("args"), dict) else {}
                if call.get("name") == "run_command" and isinstance(arguments.get("CommandLine"), str):
                    directory = arguments.get("Cwd")
                    item = self.command(arguments["CommandLine"], at,
                                        **({"cwd": directory} if isinstance(directory, str) else {}))
                else:
                    item = self.tool(_text(call.get("name")) or "tool", arguments, at)
                self.pending.append(item)
        elif record.get("source") == "MODEL" and kind != "CONVERSATION_HISTORY":
            # Every step that follows a planner response is the result of its
            # next tool call, in the order the calls were issued.
            text = _STEP_TIMING.sub("", content)
            item = self.pending.popleft() if self.pending else self.tool(_text(kind).lower() or "tool", {}, at)
            status = record.get("status")
            self.resolve(item, text, failed=status == "ERROR", exit_code=_exit_code(text),
                         status="inProgress" if status not in {"DONE", "ERROR"} else None)
            if at is not None:
                self.activity[self.turns[-1]["id"]] = at

    def begin_instruction(self, text, at):
        if self.current is not None:
            self.end_turn("completed", self.activity.get(self.current["id"]))
        self.pending.clear()
        self.instructed = True
        self.add("userMessage", at, self.begin_turn(at), content=[{"type": "text", "text": _bounded(text)}])

    def system_message(self, content, at):
        message = _ANTIGRAVITY_MESSAGE.search(content)
        sender = _identifier(message["sender"]) if message else None
        if not sender:
            return  # A reminder or a background task notice, not an instruction.
        body = message["body"].strip()
        if body.endswith("</SYSTEM_MESSAGE>"):
            body = body[:-len("</SYSTEM_MESSAGE>")].rstrip()
        if not self.instructed:
            self.parent = sender
        if sender != self.parent:
            body = f"Message from conversation {sender}:\n\n{body}"
        if body:
            self.begin_instruction(body, at)

    def final_status(self, turn):
        if self.last_status == "ERROR":
            return "failed"
        return "completed" if self.last_status == "DONE" else "inProgress"


_PROJECTIONS = {"codex": _CodexProjection, "claude": _ClaudeProjection, "antigravity": _AntigravityProjection}


def _decompression_executable():
    for candidate in (shutil.which("zstd"), "/opt/homebrew/bin/zstd", "/usr/local/bin/zstd"):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _decompressed_lines(path):
    """Yield the lines of a Zstandard-compressed transcript."""
    executable = _decompression_executable()
    if executable is None:
        raise CoordinationError(COMPRESSED_TRANSCRIPT_UNREADABLE)
    try:
        process = subprocess.Popen([executable, "-dc", "--", path], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as error:
        raise CoordinationError(COMPRESSED_TRANSCRIPT_UNREADABLE) from error
    expired = threading.Event()

    def terminate():
        expired.set()
        process.kill()

    timer = threading.Timer(DECOMPRESSION_SECONDS, terminate)
    timer.daemon = True
    timer.start()
    completed = False
    try:
        yield from _lines(process.stdout)
        try:
            completed = process.wait(timeout=DECOMPRESSION_SECONDS) == 0 and not expired.is_set()
        except subprocess.TimeoutExpired:
            completed = False
    finally:
        timer.cancel()
        if process.poll() is None:
            process.kill()
        process.stdout.close()
        process.wait()
    if not completed:
        raise CoordinationError(COMPRESSED_TRANSCRIPT_UNREADABLE)


def _plain_lines(path):
    with open(path, "rb") as stream:
        yield from _lines(stream)


def read_transcript(provider, transcript_path, *, thread_id):
    """Project a provider transcript into `{"id": thread_id, "turns": [...]}`."""
    projection_type = _PROJECTIONS.get(provider)
    if projection_type is None:
        raise CoordinationError("Subagent transcripts of this provider are not supported.")
    if not isinstance(transcript_path, (str, os.PathLike)) or not str(transcript_path):
        raise CoordinationError(TRANSCRIPT_UNAVAILABLE)
    path = os.fspath(transcript_path)
    if not os.path.lexists(path):
        raise CoordinationError(TRANSCRIPT_UNAVAILABLE)
    if _file_status(path) is None:
        raise CoordinationError(TRANSCRIPT_UNREADABLE)
    projection = projection_type()
    try:
        for line in _decompressed_lines(path) if path.endswith(".zst") else _plain_lines(path):
            record = _record(line)
            if record is not None:
                projection.accept(record)
    except FileNotFoundError as error:
        raise CoordinationError(TRANSCRIPT_UNAVAILABLE) from error
    except OSError as error:
        raise CoordinationError(TRANSCRIPT_UNREADABLE) from error
    return {"id": thread_id, "turns": projection.result()}
