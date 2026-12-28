"""Offset-indexed JSONL transcript storage with lock-free O(1) window reads.

Directory layout per conversation:
  <db_dir>/transcripts/<safe_id[:2]>/<safe_id>/
    live.jsonl          Append-only journal of the frames applied to turns that no
                        committed save reflects yet, each turn from a checkpoint of
                        its state; retired once a save reflects every turn in it.
    transport.jsonl     Claude transport frames since the provider projection last
                        saved its adapter state, replayed when the projection restores.
    turns.compact.jsonl One UTF-8 JSON line per finalized turn, pre-abridged
                        with byte coordinates into turns.full.jsonl.
    turns.full.jsonl    Append-only finalized turns. Command outputs longer than
                        the retained display are shortened (see output_retention).
    outputs/<digest>.txt
                        One complete command output per turn and item, written
                        once in order.
    meta.json           Small top-level thread metadata excluding turns.
"""
from __future__ import annotations

import contextlib
import copy
from collections import OrderedDict, deque
import fcntl
import hashlib
import itertools
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
import weakref
from pathlib import Path
from typing import Any

from . import transcript_compression
from . import transcript_generations as generations
from .history_window import RECENT_TURNS, abridge_turn, turn_messages
from .output_retention import (EVIDENCE_CHUNK_CHARACTERS, OUTPUT_DIRECTORY, RECEIVED_DIGEST_FIELD, RETAINED_FIELDS,
                               RETENTION_FIELD, REVISION_FIELD, OutputAccumulator, OutputFile, apply_display, is_display, mark_stored, output_path, oversized, promote_checkpoint,
                               published_path, retain_item, retain_turn, stale_output_refresh, store_complete_output)

# Journal lines that are not provider frames begin with these keys. JSON encodes a line
# break inside a frame as an escape, so a line start is never inside a frame.
# A checkpoint sets the state of the turns it lists. Every journal this version writes
# begins with one, so the journal holds each of its turns from a known state onward; a
# journal that does not is an earlier version's (see TranscriptStore._merge_live_tail).
JOURNAL_CHECKPOINT_PREFIX = b'{"journalCheckpoint":'
# An evidence line holds a bounded part of a complete output stored nowhere else
# ("turn", "item", "offset", "text"). Display readers pass over it unread.
JOURNAL_EVIDENCE_PREFIX = b'{"journalEvidence":'
# A recovery line holds the raw frame of an entry whose write failed, after the checkpoint
# of the new journal reflecting it (see TranscriptStore._rotate_live). Display readers pass
# over it unread; output recovery applies it before that checkpoint.
JOURNAL_RECOVERY_PREFIX = b'{"journalRecovery":'
# A save snapshot names the number of the last live journal entry it reflects under this
# key (see TranscriptStore.live_mark); prepare_turns_write removes it.
LIVE_MARK_FIELD = "__liveJournalMark__"
# Bytes this process journals for a conversation before a committed save starts a new
# journal holding only the turns that changed after that save.
LIVE_ROTATION_BYTES = 8 << 20
# After a save, a journal holding this many frames after its checkpoint, at least as many
# bytes as that checkpoint, is replaced by a new checkpoint: a cold read replays a bounded
# number of frames, and a journal is written at most about twice.
LIVE_REPLAY_FRAMES = 32
# Bytes of unwritten journal entries and outputs held for the next new journal after a
# failed write; the oldest are dropped past it (and logged), so a failing disk never grows
# memory without bound.
LIVE_CARRIED_BYTES = 32 << 20
# After consecutive failed new journals, another is attempted by the next frame once the
# carried bytes have doubled or this delay has passed, doubling with each failure: work
# linear in what is received, however the frames are paced. A save may always repair.
LIVE_RETRY_SECONDS = 1.0
# Seconds a history save waits for the journal to hold every frame its snapshot reflects;
# it then retries later (see JournalBusy) rather than hold the shared persistence worker.
LIVE_FLUSH_WAIT_SECONDS = 0.05
# Bytes read from each journal line before deciding whether to decode it.
JOURNAL_LINE_PEEK_BYTES = 64
JOURNAL_SKIP_BYTES = 1 << 16
# Journal recovery decodes a longer line only when it names an item being recovered.
JOURNAL_DECODE_BYTES = 1 << 20
# Attempts a reader makes to read rows and journal of one journal file (see read_window).
LIVE_READ_ATTEMPTS = 3
# A record file no save touched for this long is compressed by retention.
IDLE_COMPRESSION_SECONDS = 7 * 86400


class SavedHistory(dict):
    """History with the consumed legacy journal prefix, excluded from JSON."""
    legacy_coverage = None


class _JournalsChanged(Exception):
    """A journal was moved aside or replaced while output recovery read the journals."""


class JournalBusy(sqlite3.OperationalError):
    """The live journal does not yet hold every frame a save reflects; the save retries."""

    def __init__(self, message: str = "The live journal is busy being written; the save is retried.") -> None:
        super().__init__(message)
        # Classified with SQLITE_BUSY, so BrowserPersistence retries the save after a short delay.
        self.sqlite_errorcode = 5


def _journal_frames(journal, *, evidence: bool, needles: tuple[bytes, ...] = (), admit=None):
    """Decode complete journal lines from the current position, one at a time.

    Evidence and recovery lines are passed over in bounded reads, or with ``evidence`` are
    yielded.
    With ``needles`` a line longer than JOURNAL_DECODE_BYTES is decoded only when
    ``admit`` accepts the set of needles it contains (by default, any); it is otherwise
    passed over in bounded reads.
    """
    while True:
        start = journal.tell()
        line = journal.readline(JOURNAL_LINE_PEEK_BYTES)
        if not line:
            return
        if not evidence and (line.startswith(JOURNAL_EVIDENCE_PREFIX) or line.startswith(JOURNAL_RECOVERY_PREFIX)):
            if not _skip_line(journal, line):
                return
            continue
        if not line.endswith(b"\n"):
            if needles and not line.startswith(JOURNAL_EVIDENCE_PREFIX):
                line += journal.readline(JOURNAL_DECODE_BYTES)
                if not line.endswith(b"\n"):
                    found = _scan_line(journal, line, needles)
                    if found is None:
                        return  # A line still being appended.
                    if not (admit(found) if admit is not None else found):
                        continue
                    journal.seek(start)
                    line = journal.readline()
            else:
                line += journal.readline()
            if not line.endswith(b"\n"):
                return  # A line still being appended.
        try:
            parsed = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(parsed, dict):
            yield parsed


def _skip_line(journal, line: bytes) -> bool:
    """Read past the rest of a line in bounded parts; False when it is not yet complete."""
    while not line.endswith(b"\n"):
        line = journal.readline(JOURNAL_SKIP_BYTES)
        if not line:
            return False
    return True


_WRAPPED_DATA = re.compile(rb'"data"\s*:\s*"')


def _wrapped_frame(head: bytes) -> bool:
    """Whether a journal line is an earlier version's transport frame, whose provider line is
    the JSON string ``data`` among scalar fields (a display frame nests objects before any)."""
    brace = head.find(b"{", 1)
    return _WRAPPED_DATA.search(head[:brace] if brace > 0 else head) is not None


def _scan_line(journal, head: bytes, needles: tuple[bytes, ...]) -> set[bytes] | None:
    """Read past the rest of a line; the ``needles`` it contains, or None when incomplete.

    Needles naming a field inside a JSON-encoded string (beginning with an escaped quote)
    count only in an earlier version's transport frame: elsewhere that text is the content
    of some output, not a field of the frame.
    """
    if not _wrapped_frame(head):
        needles = tuple(needle for needle in needles if not needle.startswith(b'\\"'))
    else:
        needles = tuple(needle for needle in needles if needle.startswith(b'\\"'))
    if not needles:
        return set() if _skip_line(journal, head) else None
    keep = max(len(needle) for needle in needles) - 1
    found = {needle for needle in needles if needle in head}
    carry = head[-keep:] if keep else b""
    while True:
        block = journal.readline(JOURNAL_SKIP_BYTES)
        if not block:
            return None
        data = carry + block
        found.update(needle for needle in needles if needle not in found and needle in data)
        if block.endswith(b"\n"):
            return found
        carry = data[-keep:] if keep else b""


_IDENTIFIER_FIELDS = ("id", "itemId", "turnId", "item", "turn")


def _delta_revision(entry: dict, current: str | None) -> str:
    """The output revision a journaled delta extends: the one it names; otherwise (an
    earlier version's delta) the stream's current revision, or one named after the delta."""
    revision = entry.get(REVISION_FIELD)
    if isinstance(revision, str):
        return revision
    return current if current is not None else f"journal-{entry.get('observed_at')}"


def _identifier_needles(value: str) -> tuple[bytes, ...]:
    """How an identifier appears as a field of a journal line: a JSON member naming it, and
    that member inside a JSON-encoded string (an earlier version's transport frame holds
    the provider's line as ``data``). Output text quoting the same member never matches the
    first form, whose quotes such text has escaped."""
    needles = []
    for field in _IDENTIFIER_FIELDS:
        for separator in (":", ": ", " :", " : "):  # As JSON encoders separate members.
            member = json.dumps(field) + separator + json.dumps(value, ensure_ascii=False)
            needles.append(member.encode("utf-8", "surrogatepass"))
            needles.append(json.dumps(member, ensure_ascii=False)[1:-1].encode("utf-8", "surrogatepass"))
    return tuple(needles)


def _holds_evidence(journal) -> bool:
    """Whether an open journal holds evidence lines; read from its start in bounded blocks."""
    mark = b"\n" + JOURNAL_EVIDENCE_PREFIX
    carry = b"\n"
    journal.seek(0)
    while True:
        block = journal.read(1 << 20)
        if not block:
            return False
        data = carry + block
        if mark in data:
            return True
        carry = data[-(len(mark) - 1):]


def _journal_file_frames(path: Path, needles: tuple[bytes, ...] = (), admit=None):
    """Every frame and evidence line of a journal file, from its start, one at a time."""
    try:
        journal = open(path, "rb")
    except OSError:
        return
    with journal:
        yield from _journal_frames(journal, evidence=True, needles=needles, admit=admit)


def _end_with_complete_line(fd: int) -> None:
    """Remove an incomplete last line (a write that stopped inside it) from a journal opened
    for appending. Readers never apply such a line; a later frame must not complete it."""
    size = end = os.fstat(fd).st_size
    while end > 0:
        start = max(0, end - JOURNAL_SKIP_BYTES)
        block = os.pread(fd, end - start, start)
        index = block.rfind(b"\n")
        if index >= 0:
            end = start + index + 1
            break
        end = start
    if end != size:
        os.ftruncate(fd, end)


def _output_checkpoint(line: bytes) -> bytes | None:
    """A checkpoint line reduced to the output items still running in its turns, where a
    stream continued by the frames after it begins; with its newline, or None when it cannot
    be read. Finished items' outputs are not continued by deltas."""
    try:
        value = json.loads(line)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    turns = [{**{key: field for key, field in turn.items() if key != "items"},
              "items": [item for item in turn.get("items") or [] if isinstance(item, dict)
                        and item.get("status") in (None, "inProgress")
                        and (RETENTION_FIELD in item or any(field in item for field in RETAINED_FIELDS))]}
             for turn in value.get("turns") or [] if isinstance(turn, dict)]
    return _encode_line({**value, "turns": turns})


def _listed(directory: Path, prefix: str, suffix: str) -> list[Path]:
    """The files of ``directory`` named ``prefix``...``suffix``. Unlike a glob, a directory that
    cannot be listed raises (OSError) rather than appearing empty; a missing one is empty."""
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return []
    return [directory / name for name in names if name.startswith(prefix) and name.endswith(suffix)]


def _remove_abandoned_staging(directory: Path) -> None:
    """Remove the staged new journals (``<name>.<pid>.<id>.new``) of processes no longer running."""
    try:
        staged = [*directory.glob("live.jsonl.*.new"), *directory.glob("transport.jsonl.*.new")]
    except OSError:
        return
    for path in staged:
        try:
            pid = int(path.name.split(".")[2])
        except (IndexError, ValueError):
            continue
        if pid == os.getpid():
            continue
        try:
            os.kill(pid, 0)
            continue  # Still running: it may yet put the journal in place.
        except ProcessLookupError:
            pass
        except OSError:
            continue
        try:
            path.unlink()
        except OSError:
            pass


def _file_identity(status) -> tuple | None:
    return (status.st_dev, status.st_ino) if status is not None else None


def _encode_line(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8", "surrogatepass")


def _frame_turn_id(frame: dict) -> str | None:
    params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
    turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
    # A native Muse item names its turn inside the item.
    item = params.get("item") if isinstance(params.get("item"), dict) else {}
    turn_id = params.get("turnId") or turn.get("id") or (item.get("turnId") if is_native_item(item) else None)
    return str(turn_id) if turn_id else None


class _LiveJournal:
    """One conversation's live journal writer, in the order its frames were applied.

    Entries are queued under the lock that orders application (the session lock) and
    written in that order under the conversation's append lock. Fields other than ``fd``
    are guarded by TranscriptStore._live_lock.
    """
    __slots__ = ("queue", "queued", "written", "present", "changed", "bytes", "checkpoint", "frames",
                 "state", "evidence",
                 "fd", "identity", "torn", "failed", "repair", "carried", "carried_lines", "carried_bytes", "failed_rotations", "retry_bytes", "retry_at", "path")

    def __init__(self) -> None:
        self.queue: deque = deque()  # (number, kind, line, outputs, keep)
        self.queued = 0  # Entries numbered so far.
        self.written = 0  # The last entry written, or abandoned after a failed write.
        # Turns whose state the current journal holds from one of its checkpoints.
        self.present: set[str] = set()
        # turn id -> number of its last entry that no committed save is known to reflect.
        self.changed: dict[str, int] = {}
        self.bytes = 0  # Bytes queued for the current journal by this process.
        self.checkpoint = 0  # Bytes of its leading checkpoint line.
        self.frames = 0  # Entries queued after that checkpoint.
        # "absent" (no journal), "current" (begins with a checkpoint), "earlier" (an earlier
        # version's journal) or None (not yet examined).
        self.state: str | None = None
        self.evidence: bool | None = None  # Whether the current journal holds evidence lines.
        self.fd: int | None = None
        self.path: str | None = None  # The journal's path, once used.
        self.identity: tuple | None = None  # (st_dev, st_ino) of this journal's file, once known.
        self.torn = False  # The journal ends inside a line (a failed or interrupted write).
        # The first entry not written since the last new journal: that journal lacks it, so
        # later frames are not written to it and saves through it wait for a new journal.
        self.failed: int | None = None
        # The queued new journal that will hold every entry after ``failed`` (until written).
        self.repair: int | None = None
        # Evidence of entries not written, for the next new journal: (turn, item) -> output;
        # a later revision of an output replaces an earlier one.
        self.carried: dict = {}
        # Frames not written after a failed write: their raw content is written to the next new
        # journal as recovery lines (see _rotate_live), whose checkpoint reflects them.
        self.carried_lines: deque = deque()
        self.carried_bytes = 0  # Memory of carried outputs' text and carried_lines.
        # Consecutive new journals that failed after more than their checkpoint was written.
        # After the first, a frame queues the next only once twice as much is carried
        # (retry_bytes): such retries rewrite what is carried, so their work stays linear.
        self.failed_rotations = 0
        self.retry_bytes = 0
        self.retry_at = 0.0

# Journal recovery flushes all of its writers once this many characters are buffered.
JOURNAL_RECOVERY_BUFFER_CHARACTERS = 4 << 20
from .muse_items import apply_native_delta, is_native_item, native_item_view
from .timeline_clock import seconds

_SAFE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,119}")
_MAX_COALESCED_PREAD = 64 * 1024 * 1024
_FULL_READ_BATCH_BYTES = 16 * 1024 * 1024
HEAD_SCHEMA = """CREATE TABLE IF NOT EXISTS transcript_heads (
    thread_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, metadata_generation INTEGER NOT NULL,
    legacy_journal TEXT)"""


def transcript_head(db, thread_id):
    try:
        row = db.execute("SELECT revision, metadata_generation, legacy_journal FROM transcript_heads "
                         "WHERE thread_id=?", (thread_id,)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        row = None  # Read-only access to a legacy snapshot.
    return tuple(row) if row else (0, 0, None)


def read_metadata(directory, generation):
    try:
        return json.loads(generations.metadata_path(directory, generation).read_bytes().decode(
            "utf-8", "surrogatepass"))
    except FileNotFoundError:
        if generation:
            raise
        return None


THREAD_TURNS_SCHEMA = """
CREATE TABLE IF NOT EXISTS thread_turns (
    thread_id TEXT NOT NULL,
    turn_seq INTEGER NOT NULL,
    turn_id TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at REAL,
    completed_at REAL,
    compact_offset INTEGER NOT NULL,
    compact_length INTEGER NOT NULL,
    full_offset INTEGER NOT NULL,
    full_length INTEGER NOT NULL,
    file_generation INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (thread_id, turn_seq)
);
CREATE INDEX IF NOT EXISTS thread_turns_turn_id_idx
    ON thread_turns (thread_id, turn_id, turn_seq DESC);
"""


def safe_thread_id(thread_id: str) -> str:
    """Map an arbitrary thread_id to a collision-free sharded directory name."""
    if not isinstance(thread_id, str) or not thread_id:
        raise ValueError("Thread identifier must be a non-empty string.")
    if _SAFE_ID_PATTERN.fullmatch(thread_id) and "~" not in thread_id:
        return thread_id
    digest = hashlib.sha256(thread_id.encode("utf-8", "surrogatepass")).hexdigest()
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", thread_id)[:48]
    return f"{digest[:16]}~{cleaned}"


def transcript_root(database_path: str | Path) -> Path:
    return Path(database_path).expanduser().resolve().parent / "transcripts"


def thread_directory(database_path: str | Path, thread_id: str) -> Path:
    safe_id = safe_thread_id(thread_id)
    return transcript_root(database_path) / safe_id[:2].lower() / safe_id


def maintenance_candidates(database_path, indexed):
    yield from sorted(indexed)
    root = transcript_root(database_path)
    known = {thread_directory(database_path, tid) for tid in indexed}
    for directory in root.glob("*/*"):
        if directory in known or not directory.is_dir():
            continue
        tid = directory.name
        if "~" in tid:
            try:
                tid = json.loads((directory / "identity.json").read_bytes())
            except FileNotFoundError:
                tid = (read_metadata(directory, 0) or {}).get("id")
        if isinstance(tid, str) and tid and thread_directory(database_path, tid) == directory:
            yield tid


def ensure_schema(db: sqlite3.Connection) -> None:
    """Ensure the additive thread_turns offset index exists with all columns."""
    db.execute(HEAD_SCHEMA)
    exists = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='thread_turns'"
    ).fetchone()
    if not exists:
        db.executescript(THREAD_TURNS_SCHEMA)
        return
    columns = {row[1] for row in db.execute("PRAGMA table_info(thread_turns)")}
    required = {
        "thread_id",
        "turn_seq",
        "turn_id",
        "compact_offset",
        "compact_length",
        "full_offset",
        "full_length",
    }
    if not required <= columns or "digest" in columns or "item_count" in columns:
        db.execute("DROP TABLE thread_turns")
        db.executescript(THREAD_TURNS_SCHEMA)
        return
    if "status" not in columns:
        db.execute("ALTER TABLE thread_turns ADD COLUMN status TEXT NOT NULL DEFAULT 'completed'")
    if "started_at" not in columns:
        db.execute("ALTER TABLE thread_turns ADD COLUMN started_at REAL")
    if "completed_at" not in columns:
        db.execute("ALTER TABLE thread_turns ADD COLUMN completed_at REAL")
    if "UNIQUE" in (exists[0] or "").upper():
        db.executescript("""
            CREATE TABLE thread_turns_migrated (
                thread_id TEXT NOT NULL,
                turn_seq INTEGER NOT NULL,
                turn_id TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at REAL,
                completed_at REAL,
                compact_offset INTEGER NOT NULL,
                compact_length INTEGER NOT NULL,
                full_offset INTEGER NOT NULL,
                full_length INTEGER NOT NULL,
                PRIMARY KEY (thread_id, turn_seq)
            );
            INSERT INTO thread_turns_migrated (
                thread_id, turn_seq, turn_id, status, started_at, completed_at,
                compact_offset, compact_length, full_offset, full_length
            )
            SELECT thread_id, turn_seq, turn_id, status, started_at, completed_at,
                   compact_offset, compact_length, full_offset, full_length
            FROM thread_turns;
            DROP TABLE thread_turns;
            ALTER TABLE thread_turns_migrated RENAME TO thread_turns;
        """)
    if "file_generation" not in columns or "UNIQUE" in (exists[0] or "").upper():
        db.execute("ALTER TABLE thread_turns ADD COLUMN file_generation INTEGER NOT NULL DEFAULT 0")
    db.execute(
        "CREATE INDEX IF NOT EXISTS thread_turns_turn_id_idx ON thread_turns (thread_id, turn_id, turn_seq DESC)"
    )


def _quick_turn_stamp(value):
    """Compare every provider field without serializing unchanged history.
    Keep large strings out of the index cache. Dicts/lists are mutable, so
    their cached structure must be independent of the provider's objects.
    """
    if isinstance(value, dict):
        return {key: _quick_turn_stamp(part) for key, part in value.items()}
    if isinstance(value, list):
        return [_quick_turn_stamp(part) for part in value]
    if isinstance(value, str) and len(value) > 4096:
        return hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest()
    return value


_COMPRESSIBLE_RECORD_FILE = re.compile(r"turns\.(?:full|compact)(?:\.[1-9][0-9]*)?\.jsonl")


def _pread_exact(source, length: int, offset: int) -> bytes:
    """Read ``length`` bytes at ``offset`` from a descriptor or an ``open_reader`` source."""
    if not isinstance(source, int):
        return source.pread(length, offset)
    fd = source
    chunks = []
    remaining = length
    position = offset
    while remaining > 0:
        piece = os.pread(fd, min(remaining, _MAX_COALESCED_PREAD), position)
        if not piece:
            break
        chunks.append(piece)
        read_len = len(piece)
        remaining -= read_len
        position += read_len
    return b"".join(chunks) if len(chunks) != 1 else chunks[0]


def _pread_ranges(fd: int, ranges: list[tuple[int, int]], *, max_gap: int = 65536) -> list[bytes]:
    """Read (offset, length) byte ranges, coalescing nearby spans while skipping superseded gaps."""
    if not ranges:
        return []
    indexed = sorted(enumerate(ranges), key=lambda item: item[1][0])
    out: list[bytes] = [b""] * len(ranges)
    group_start = indexed[0][1][0]
    group_end = group_start + indexed[0][1][1]
    group_items = [indexed[0]]
    for entry in indexed[1:]:
        off, length = entry[1]
        end = off + length
        if off - group_end <= max_gap:
            if end > group_end:
                group_end = end
            group_items.append(entry)
        else:
            buf = _pread_exact(fd, group_end - group_start, group_start)
            for orig_idx, (r_off, r_len) in group_items:
                rel = r_off - group_start
                out[orig_idx] = buf[rel : rel + r_len]
            group_start, group_end, group_items = off, end, [entry]
    buf = _pread_exact(fd, group_end - group_start, group_start)
    for orig_idx, (r_off, r_len) in group_items:
        rel = r_off - group_start
        out[orig_idx] = buf[rel : rel + r_len]
    return out


def read_generation_rows(directory, rows, kind):
    """Coalesce adjacent ranges within a generation and bound decoded batch size."""
    from itertools import groupby
    for generation, group in groupby(rows, key=lambda row: row["file_generation"] if "file_generation" in row.keys() else 0):
        with transcript_compression.open_reader(generations.record_path(directory, kind, generation)) as source:
            batch, size = [], 0
            for row in group:
                length = row[kind + "_length"]
                batch.append((row[kind + "_offset"], length))
                size += length
                if size >= _FULL_READ_BATCH_BYTES:
                    yield from _pread_ranges(source, batch)
                    batch, size = [], 0
            yield from _pread_ranges(source, batch)


class _TurnMessageCache:
    """Recently read turn messages, bounded by the number of characters they hold."""

    LIMIT_CHARACTERS = 4 << 20
    ENTRY_CHARACTERS = 256  # Allowance for the identifiers and containers of each turn.

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple, tuple[int, tuple]] = OrderedDict()
        self._characters = 0

    def get(self, key: tuple) -> tuple | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            self._entries.move_to_end(key)
            return entry[1]

    def put(self, key: tuple, messages: tuple) -> None:
        size = self.ENTRY_CHARACTERS + sum(len(message[4]) for message in messages)
        if size > self.LIMIT_CHARACTERS // 8:
            return
        with self._lock:
            replaced = self._entries.pop(key, None)
            self._entries[key] = (size, messages)
            self._characters += size - (replaced[0] if replaced else 0)
            while self._characters > self.LIMIT_CHARACTERS:
                self._characters -= self._entries.popitem(last=False)[1][0]


def _chain_first(first, rest):
    yield first
    yield from rest


def _merge_item(existing: dict, item: dict) -> None:
    """Update a reconstructed item; a complete output, or none (null), clears an earlier
    shortening record."""
    existing.update(copy.deepcopy(item))
    if RETENTION_FIELD not in item and any(field in item and (item[field] is None or isinstance(item[field], str))
                                           for field in RETAINED_FIELDS):
        existing.pop(RETENTION_FIELD, None)


def _close_live_fds(journals: dict, transport_fds: dict, lock: threading.Lock) -> None:
    with lock:
        descriptors = [journal.fd for journal in journals.values() if journal.fd is not None]
        for journal in journals.values():
            journal.fd = None
        descriptors += list(transport_fds.values())
        transport_fds.clear()
    for fd in descriptors:
        try:
            os.close(fd)
        except OSError:
            pass


class _ClaudeJournalReplay:
    """Replay Claude stream-json frames from a live journal into turn items.

    Stream indices restart at 0 for every API message in a tool loop, so blocks
    are keyed by message. Text and thinking blocks have no native identifier;
    their item IDs include the message identity so later messages never
    overwrite earlier ones. Subagent frames (``parent_tool_use_id``) are not
    part of the root conversation and are skipped.
    """

    def __init__(self, turn: dict, items_by_id: dict[str, dict]) -> None:
        self.turn = turn
        self.items_by_id = items_by_id
        self.message_id: str | None = None
        self.ordinal = 0
        self.blocks: dict[int, dict] = {}
        self.tool_inputs: dict[int, str] = {}
        self.message_items: dict[str, list[dict]] = {}
        self.item_messages: dict[str, str] = {}
        self.stop_reason: str | None = None
        self.first_message_id: str | None = None
        self.started_at: float | None = None
        self.last_observed_at: float | None = None
        self.observed_items: set[str] = set()
        self.confirmed: set[str] = set()

    def seed(self, stream_seed: dict | None) -> None:
        """Continue the checkpointed message, so a journal that a checkpoint
        truncated mid-block can deliver deltas to the open block."""
        if not isinstance(stream_seed, dict) or not isinstance(stream_seed.get("message_id"), str):
            return
        self.message_id = self.first_message_id = stream_seed["message_id"]
        self.ordinal = 1
        key = self._message_key()
        blocks = stream_seed.get("blocks") if isinstance(stream_seed.get("blocks"), dict) else {}
        for index, block in blocks.items():
            item = self.items_by_id.get(block.get("id")) if isinstance(block, dict) else None
            if isinstance(index, int) and item is not None:
                self.blocks[index] = item
                if item["id"] not in self.item_messages:
                    self.message_items.setdefault(key, []).append(item)
                    self.item_messages[item["id"]] = key
        confirmed = stream_seed.get("confirmed")
        self.confirmed.update(item_id for item_id in (confirmed or ()) if item_id in self.items_by_id)

    def _message_key(self) -> str:
        return self.message_id or f"m{self.ordinal}"

    def _add(self, item: dict, observed_at, *, restart: bool = False) -> dict:
        existing = self.items_by_id.get(item["id"])
        if existing is not None:
            for key, value in item.items():
                # A replayed block start rebuilds streamed text from its deltas.
                if key not in {"text", "summary"} or restart or not existing.get(key):
                    existing[key] = copy.deepcopy(value)
            # An item restored from a checkpoint still belongs to this message,
            # so its complete assistant frame confirms it instead of copying it.
            if existing["id"] not in self.item_messages:
                key = self._message_key()
                self.message_items.setdefault(key, []).append(existing)
                self.item_messages[existing["id"]] = key
            return existing
        if isinstance(observed_at, (int, float)):
            item["timelineAt"] = observed_at
            self.observed_items.add(item["id"])
        self.turn.setdefault("items", []).append(item)
        self.items_by_id[item["id"]] = item
        key = self._message_key()
        self.message_items.setdefault(key, []).append(item)
        self.item_messages[item["id"]] = key
        return item

    @staticmethod
    def _block_item(block: dict, item_id: str) -> dict | None:
        kind = block.get("type")
        if not isinstance(kind, str):
            return None
        text, thinking = block.get("text"), block.get("thinking")
        if kind == "text":
            return {"id": item_id, "type": "agentMessage", "text": text if isinstance(text, str) else ""}
        if kind in {"thinking", "redacted_thinking"}:
            return {"id": item_id, "type": "reasoning", "summary": [thinking if isinstance(thinking, str) else ""]}
        if kind == "tool_use":
            arguments, identifier, name = block.get("input"), block.get("id"), block.get("name")
            return {"id": identifier if isinstance(identifier, str) and identifier else item_id, "type": "mcpToolCall",
                    "tool": name if isinstance(name, str) else "tool",
                    "arguments": arguments if isinstance(arguments, dict) else {}, "status": "inProgress"}
        return None

    def observe(self, payload: dict, observed_at) -> None:
        if payload.get("parent_tool_use_id"):
            return
        if isinstance(observed_at, (int, float)):
            if self.started_at is None:
                self.started_at = observed_at
            self.last_observed_at = observed_at
        kind = payload.get("type")
        if kind == "stream_event":
            self._stream(payload.get("event") if isinstance(payload.get("event"), dict) else {}, observed_at)
        elif kind == "assistant":
            self._assistant(payload.get("message") if isinstance(payload.get("message"), dict) else {}, observed_at)
        elif kind == "user":
            self._user(payload.get("message") if isinstance(payload.get("message"), dict) else {})

    def _begin_message(self, message_id) -> None:
        if isinstance(message_id, str) and message_id and message_id == self.message_id:
            return
        self.ordinal += 1
        self.message_id = message_id if isinstance(message_id, str) and message_id else None
        if self.message_id and self.first_message_id is None:
            self.first_message_id = self.message_id
        self.blocks, self.tool_inputs, self.stop_reason = {}, {}, None

    def _stream(self, event: dict, observed_at) -> None:
        ev_type = event.get("type")
        idx = event.get("index", 0)
        if not isinstance(idx, int) or isinstance(idx, bool):
            return  # Malformed frames must not prevent replay of later frames.
        if ev_type == "message_start":
            message = event.get("message") if isinstance(event.get("message"), dict) else {}
            self._begin_message(message.get("id"))
        elif ev_type == "content_block_start":
            block = event.get("content_block") if isinstance(event.get("content_block"), dict) else {}
            item = self._block_item(block, f"claude-{self._message_key()}-{idx}")
            if item is not None:
                self.blocks[idx] = self._add(item, observed_at, restart=block.get("type") != "tool_use")
                if block.get("type") == "tool_use":
                    self.tool_inputs[idx] = ""
        elif ev_type == "content_block_delta":
            target = self.blocks.get(idx)
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            if target is None:
                return
            text = delta.get("text"), delta.get("thinking"), delta.get("partial_json")
            if delta.get("type") == "text_delta" and isinstance(text[0], str):
                target["text"] = str(target.get("text") or "") + text[0]
            elif delta.get("type") == "thinking_delta" and isinstance(text[1], str):
                summary = target.get("summary")
                if not isinstance(summary, list) or not summary or not isinstance(summary[0], str):
                    summary = target["summary"] = [""]
                summary[0] += text[1]
            elif delta.get("type") == "input_json_delta" and idx in self.tool_inputs and isinstance(text[2], str):
                self.tool_inputs[idx] += text[2]
        elif ev_type == "content_block_stop":
            target = self.blocks.get(idx)
            raw = self.tool_inputs.pop(idx, None)
            if target is not None and raw:
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    target["arguments"] = parsed
        elif ev_type == "message_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            if delta.get("stop_reason"):
                self.stop_reason = delta["stop_reason"]

    def _assistant(self, message: dict, observed_at) -> None:
        # Complete blocks confirm what the stream delivered and cover stream
        # frames lost before the journal began.
        self._begin_message(message.get("id"))
        if isinstance(message.get("stop_reason"), str):
            self.stop_reason = message["stop_reason"]
        siblings = self.message_items.setdefault(self._message_key(), [])
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or not isinstance(block.get("type"), str):
                continue
            kind = block.get("type")
            if kind == "tool_use" and isinstance(block.get("id"), str) and block["id"]:
                item = self._block_item(block, block["id"])
                existing = self.items_by_id.get(block["id"])
                if existing is None:
                    self._add(item, observed_at)
                elif item["arguments"]:
                    existing["arguments"] = item["arguments"]
                continue
            item_type = {"text": "agentMessage", "thinking": "reasoning", "redacted_thinking": "reasoning"}.get(kind)
            if item_type is None:
                continue
            existing = next((i for i in siblings if i.get("type") == item_type and i["id"] not in self.confirmed), None)
            if existing is None:
                existing = self._add(self._block_item(block, f"claude-{self._message_key()}-a{len(siblings)}"), observed_at)
                siblings = self.message_items[self._message_key()]
            text, thinking = block.get("text"), block.get("thinking")
            if item_type == "agentMessage" and isinstance(text, str) and len(text) > len(str(existing.get("text") or "")):
                existing["text"] = text
            elif item_type == "reasoning" and isinstance(thinking, str) and thinking \
                    and len(thinking) > len(str((existing.get("summary") or [""])[0] or "")):
                existing["summary"] = [thinking]
            self.confirmed.add(existing["id"])

    def _user(self, message: dict) -> None:
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "tool_result" \
                    or not isinstance(block.get("tool_use_id"), str):
                continue
            item = self.items_by_id.get(block["tool_use_id"])
            if item is not None and item.get("type") == "mcpToolCall":
                item["result"] = block.get("content")
                item["status"] = "failed" if block.get("is_error") else "completed"

    def untimed_message_ids(self) -> set[str]:
        """Native message IDs with an item that has no receipt time."""
        return {key for key, items in self.message_items.items()
                if not re.fullmatch(r"m\d+", key) and any(item["id"] not in self.observed_items for item in items)}

    def apply_times(self, times: dict) -> None:
        """Apply native per-message times to items that have no receipt time."""
        if not times:
            return
        for key, items in self.message_items.items():
            moment = times.get(key)
            if not isinstance(moment, (int, float)):
                continue
            for item in items:
                if item.get("timelineAt") is None:
                    item["timelineAt"] = moment
            if self.started_at is None or moment < self.started_at:
                self.started_at = moment
            if self.last_observed_at is None or moment > self.last_observed_at:
                self.last_observed_at = moment

    def stream_state(self) -> dict:
        """The live adapter's stream position after replay: current message and blocks."""
        key = self._message_key()
        return {"message_id": self.message_id, "blocks": dict(self.blocks),
                "confirmed": {item_id for item_id in self.confirmed if self.item_messages.get(item_id) == key}}

    def finished(self) -> bool:
        tools = [item for item in self.turn.get("items", []) if item.get("type") == "mcpToolCall"]
        return self.stop_reason == "end_turn" and all(item.get("status") in {"completed", "failed"} for item in tools)

def _unique_turns(turns: list) -> list:
    """Turns with distinct ids, the first of each kept."""
    seen: set = set()
    unique = []
    for turn in turns:
        if isinstance(turn, dict) and turn.get("id") not in seen:
            seen.add(turn.get("id"))
            unique.append(turn)
    return unique


class _TurnReplay:
    """Apply journaled frames to one turn as the live session applied them.

    Streamed command output accumulates with a bounded display; the complete output is
    the live session's to write, not a reader's.
    """

    def __init__(self, turn: dict) -> None:
        self.turn = turn
        self.items: dict[str, dict] = {
            item["id"]: item for item in turn.get("items", []) if isinstance(item, dict) and item.get("id")
        }
        self.outputs: dict[str, OutputAccumulator] = {}
        self.claude = _ClaudeJournalReplay(turn, self.items)
        self.activity = False  # Whether any frame was turn activity (for a single replayed turn).
        # Native Muse items (keyed by itemId, not id) at their latest revision, and their
        # streamed visibleOutput; shown as the live adapter shows them (agent-coord-9s0y).
        self.native: dict[str, dict] = {}
        self.native_outputs: dict[str, OutputAccumulator] = {}

    def _show_native(self, native: dict) -> None:
        self._add(retain_item(native_item_view(native)))

    def _apply_native_item(self, item: dict) -> None:
        """A native Muse item snapshot: replace-iff-newer revision, as the live adapter applies it."""
        if item.get("kind") == "userMessage":
            return  # The turn's own user message is recorded by Ribbon Field, not this frame.
        item_id = item["itemId"]
        previous = self.native.get(item_id)
        if previous is not None and item.get("revision", 0) < previous.get("revision", 0):
            return
        native = copy.deepcopy(item)
        finished = native.get("status") not in {None, "inProgress"}
        streamed = self.native_outputs.get(item_id)
        if isinstance(native.get("visibleOutput"), str) and native["visibleOutput"] and not native.get("truncated"):
            self.native_outputs.pop(item_id, None)  # An authoritative snapshot restarts the stream.
        elif streamed is not None:
            apply_display(native, "visibleOutput", *streamed.render())
            if finished:
                self.native_outputs.pop(item_id, None)
        self.native[item_id] = native
        self._show_native(native)

    def _apply_native_delta(self, item_id: str, field: str, delta: str) -> None:
        native = self.native.get(item_id)
        if native is None:
            return
        if field in {"output", "visibleOutput"}:
            accumulator = self.native_outputs.get(item_id)
            if accumulator is None:
                accumulator = self.native_outputs[item_id] = OutputAccumulator.resume(
                    native.get("visibleOutput"), native.get(RETENTION_FIELD))
            accumulator.append(delta)  # Displayed by the next snapshot or finish(), not per delta.
            return
        if apply_native_delta(native, field, delta):
            self._show_native(native)

    def _restart_output(self, item: dict) -> None:
        """A snapshot naming an item's output restarts it (as when live), unless it displays
        the revision being streamed; later deltas continue from the snapshot. A snapshot
        without the field (metadata only) leaves the stream as it is."""
        accumulator = self.outputs.get(item["id"])
        if accumulator is None or "aggregatedOutput" not in item:
            return
        record = item.get(RETENTION_FIELD)
        if not (is_display(item, item.get("aggregatedOutput")) and accumulator.revision is not None
                and isinstance(record, dict) and record.get(REVISION_FIELD) == accumulator.revision):
            del self.outputs[item["id"]]

    def _add(self, item: dict) -> None:
        existing = self.items.get(item["id"])
        if existing is None:
            copied = copy.deepcopy(item)
            self.turn.setdefault("items", []).append(copied)
            self.items[item["id"]] = copied
        else:
            _merge_item(existing, item)

    def apply(self, payload: dict, entry: dict, *, single: bool = False) -> None:
        """Apply one provider frame; ``single`` frames name no turn and belong to this one."""
        turn = self.turn
        method = payload.get("method")
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
        if "retryDiagnostic" in params and params.get("turnId") == turn.get("id"):
            turn["retryDiagnostic"] = copy.deepcopy(params["retryDiagnostic"])
        if (isinstance(method, str) and method.startswith(("turn/", "item/"))
                or payload.get("type") in ("user", "assistant", "stream_event")
                and not payload.get("parent_tool_use_id")):
            self.activity = True
        if method in {"turn/started", "turn/completed", "turn/retry"}:
            incoming = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            if single:
                if method == "turn/completed" and incoming.get("id") and turn.get("id") \
                        and incoming["id"] != turn["id"]:
                    return  # A late completion of an earlier turn never ends this one (as when live).
                if incoming.get("id"):
                    turn["id"] = incoming["id"]
                elif params.get("turnId"):
                    turn["id"] = params["turnId"]
            for key, value in incoming.items():
                if key != "items":
                    turn[key] = copy.deepcopy(value)
            for item in incoming.get("items") or []:
                if isinstance(item, dict) and item.get("id"):
                    if method != "turn/completed":
                        self._restart_output(item)
                    self._add(retain_item(item, None, self.outputs.pop(item["id"], None)
                                          if method == "turn/completed" else None))
        elif method in {"item/started", "item/completed", "item/updated"} and is_native_item(params.get("item")):
            if single and not turn.get("id") and (params.get("turnId") or params["item"].get("turnId")):
                turn["id"] = params.get("turnId") or params["item"]["turnId"]
            self._apply_native_item(params["item"])
        elif method in {"item/started", "item/completed", "item/updated"}:
            if single and params.get("turnId") and not turn.get("id"):
                turn["id"] = params["turnId"]
            item = params.get("item")
            if isinstance(item, dict) and item.get("id"):
                item_id = item["id"]
                if params.get("outputRefresh"):
                    current = self.items.get(item_id)
                    if current is not None and item_id in self.outputs:
                        current = {**current, RETENTION_FIELD: {"characters": self.outputs[item_id].total}}
                    if stale_output_refresh(current, item):
                        return  # Not applied when live either.
                if method != "item/completed":
                    self._restart_output(item)
                self._add(retain_item(item, None, self.outputs.pop(item_id, None)
                                      if method == "item/completed" else None))
        elif method in {"item/agentMessage/delta", "item/commandExecution/outputDelta", "item/delta"}:
            if single and params.get("turnId") and not turn.get("id"):
                turn["id"] = params["turnId"]
            item_id = params.get("itemId")
            delta = params.get("delta")
            if method == "item/delta" and item_id in self.native and isinstance(delta, str):
                self._apply_native_delta(item_id, str(params.get("field") or "text"), delta)
                return
            target = self.items.get(item_id) if isinstance(item_id, str) else None
            if target is not None and isinstance(delta, str):
                field = ("aggregatedOutput" if method == "item/commandExecution/outputDelta"
                         else params.get("field", "text"))
                if field == "aggregatedOutput":
                    accumulator = self.outputs.get(item_id)
                    if accumulator is None:
                        record = target.get(RETENTION_FIELD)
                        accumulator = self.outputs[item_id] = OutputAccumulator.resume(
                            target.get(field), record)
                        accumulator.revision = record.get(REVISION_FIELD) if isinstance(record, dict) \
                            and isinstance(record.get(REVISION_FIELD), str) else None
                    # The revision the live process streamed, which its records name.
                    accumulator.revision = _delta_revision(entry, accumulator.revision)
                    accumulator.append(delta)
                elif field in {"text", "visibleOutput"}:
                    target[field] = (target.get(field) or "") + delta
        elif method == "session/update":
            self._session_update(params)
        elif payload.get("type") in ("stream_event", "assistant", "user"):
            self.claude.observe(payload, entry.get("observed_at"))

    def _session_update(self, params: dict) -> None:
        turn = self.turn
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        kind = update.get("sessionUpdate")
        if kind in ("user_message_chunk", "agent_message_chunk", "agent_thought_chunk",
                    "tool_call", "tool_call_update", "plan"):
            self.activity = True
        if kind in {"agent_message_chunk", "agent_thought_chunk"}:
            content = update.get("content") if isinstance(update.get("content"), dict) else {}
            text_chunk = content.get("text")
            if content.get("type") == "text" and isinstance(text_chunk, str):
                item_type = "agentMessage" if kind == "agent_message_chunk" else "reasoning"
                turn_items = turn.setdefault("items", [])
                last_item = turn_items[-1] if turn_items else None
                if not isinstance(last_item, dict) or last_item.get("type") != item_type:
                    new_id = f"live-{len(turn_items)}"
                    last_item = ({"id": new_id, "type": "agentMessage", "text": ""} if item_type == "agentMessage"
                                 else {"id": new_id, "type": "reasoning", "summary": [""]})
                    turn_items.append(last_item)
                    self.items[new_id] = last_item
                if item_type == "agentMessage":
                    last_item["text"] = (last_item.get("text") or "") + text_chunk
                else:
                    summary = last_item.setdefault("summary", [""])
                    summary[0] = (summary[0] or "") + text_chunk
        elif kind in {"tool_call", "tool_call_update"}:
            call_id = update.get("toolCallId")
            if isinstance(call_id, str) and call_id:
                existing = self.items.get(call_id)
                if existing is None:
                    existing = {"id": call_id, "type": "mcpToolCall",
                                "tool": str(update.get("title") or "tool")[:1000],
                                "arguments": {}, "status": "inProgress"}
                    turn.setdefault("items", []).append(existing)
                    self.items[call_id] = existing
                if "rawInput" in update:
                    existing["arguments"] = update["rawInput"]
                if "rawOutput" in update or "content" in update:
                    existing["result"] = update.get("rawOutput", update.get("content"))
                if "status" in update:
                    existing["status"] = {"pending": "inProgress", "in_progress": "inProgress"}.get(
                        update["status"], update["status"])

    def finish(self) -> dict:
        """The turn with streamed outputs displayed and every output bounded."""
        for item_id, accumulator in self.outputs.items():
            target = self.items.get(item_id)
            if target is not None:
                apply_display(target, "aggregatedOutput", *accumulator.render())
        self.outputs.clear()
        for item_id, accumulator in self.native_outputs.items():
            native = self.native.get(item_id)
            if native is not None:
                apply_display(native, "visibleOutput", *accumulator.render())
                self._show_native(native)
        self.native_outputs.clear()
        # Tool results assigned whole (ACP rawOutput, Claude tool results) are bounded too.
        # Items are updated in place: replay state may refer to them.
        if oversized(self.turn):
            for item in self.turn.get("items") or []:
                retained = retain_item(item)
                if retained is not item:
                    item.clear()
                    item.update(retained)
        return self.turn


class TranscriptStore:
    """Sharded JSONL transcript storage indexed by SQLite byte offsets."""

    def __init__(self, store: Any) -> None:
        self._store_ref = weakref.ref(store)
        self.database_path = Path(store.database_path).expanduser().resolve()
        self.root = transcript_root(self.database_path)
        self._live_lock = threading.Lock()
        # Each conversation's live journal writer (see _LiveJournal).
        self._journals: dict[str, _LiveJournal] = {}
        # Serializes one conversation's journal writes, rotation and retirement, so its entries
        # are written in order and a complete output's evidence parts stay contiguous.
        # Taken before _live_lock.
        self._live_append_locks: dict[str, threading.Lock] = {}
        # Signalled when journal entries are written; flush_live waits on it.
        self._live_written = threading.Condition(self._live_lock)
        # Conversations whose queued entries the journal writer thread writes (see request_drain).
        self._drain_requests: dict[str, None] = {}
        self._drain_thread: threading.Thread | None = None
        # Session callback (thread_id): a journal write failed; save so a new journal is written.
        self.live_failed = None
        # Claude transport journals written since the projection last saved its adapter state.
        self._transport_fds: dict[str, int] = {}
        self._transport_torn: set[str] = set()
        self._archive_stamps: dict[str, int] = {}  # Directory -> number of its last journal moved aside.
        # Orders appends to transport journals with merges of an earlier version's frames.
        self._transport_lock = threading.Lock()
        # After close(), a journal descriptor is closed after each write instead of kept.
        self._live_closed = False
        self._maintenance_cursor = None
        self._collection_deferred = set()
        self._write_lock = threading.Lock()
        self._thread_write_locks: dict[str, threading.Lock] = {}
        # Thread -> committed content revision and per-sequence locations/stamps.
        self._index_cache: dict[str, tuple[int, list[tuple]]] = {}
        self._meta_cache: dict[str, Any] = {}
        self._turn_messages = _TurnMessageCache()
        self.write_generation = 0
        self._schema_ready = False
        self._format_admitted = False
        self._coverage_lock = threading.Lock()
        self._coverage_build_lock = threading.Lock()
        self._coverage_changes: dict[str, bool | None] | None = None
        self._saved_threads: set[str] | None = None
        self._partial_threads: set[str] | None = None
        # Optional provider callback: thread_id -> {native message id: epoch
        # seconds}. Recovers message times for journals written before
        # frames carried observed_at.
        self.live_message_times = None
        self._finalizer = weakref.finalize(self, _close_live_fds, self._journals, self._transport_fds,
                                          self._live_lock)

    @property
    def store(self) -> Any:
        store = self._store_ref()
        if store is None:
            raise RuntimeError("CoordinationStore has been garbage-collected.")
        return store

    def _thread_lock(self, thread_id: str) -> threading.Lock:
        with self._write_lock:
            return self._thread_write_locks.setdefault(thread_id, threading.Lock())

    def directory_for(self, thread_id: str) -> Path:
        safe_id = safe_thread_id(thread_id)
        return self.root / safe_id[:2].lower() / safe_id

    def close(self) -> None:
        """Write queued journal entries, then close the journal descriptors.

        A write after this opens and closes its descriptor itself.
        """
        self.drain_all_live()
        with self._live_lock:
            self._live_closed = True
            locks = list(self._live_append_locks.items())
        for thread_id, append_lock in locks:
            with append_lock, self._live_lock:
                journal = self._journals.get(thread_id)
                if journal is not None:
                    self._release_descriptor(journal)
        _close_live_fds({}, self._transport_fds, self._live_lock)

    # ------------------------------------------------------------------
    # Complete command outputs (outputs/<digest>.txt)
    # ------------------------------------------------------------------

    def output_path(self, thread_id: str, turn_id: str, item_id: str) -> Path:
        return output_path(self.directory_for(thread_id), turn_id, item_id)

    def output_writer(self, thread_id: str, turn_id: str, item_id: str, *,
                      inline_flush: bool = False) -> OutputFile:
        """Create an append-only writer published at the item's output path.

        A live session flushes it outside its locks; ``inline_flush`` is for
        callers that hold no lock and never flush.
        """
        return OutputFile(self.output_path(thread_id, turn_id, item_id), inline_flush=inline_flush)

    def stored_output_path(self, thread_id: str, turn_id: str, item_id: str, digest: str) -> Path:
        """The published output of an item with this SHA-256."""
        return published_path(self.output_path(thread_id, turn_id, item_id), digest)

    def store_output(self, thread_id: str, turn_id: str, item_id: str, text: str, **_) -> tuple[int, str] | None:
        """Publish one complete output at its content address; return its size and SHA-256, or None.

        No other revision's file is replaced, so a reader or a late writer never
        changes an output another record names.
        """
        path = self.output_path(thread_id, turn_id, item_id)
        try:
            return store_complete_output(path, text)
        except OSError:
            return None

    def _store_journal_outputs(self, thread_id: str, turns: dict[int, Any]) -> bool:
        """Before the live journal can be truncated, write shortened outputs it holds completely.

        A shortened item without a stored file (after a handover, a crash or a
        failed write) gets one when the journal's frames for it add up to
        exactly the characters its record counts. ``turns`` is updated with
        copies; the caller's objects are not changed. Returns False when an
        output could not be written, so the journal is kept as evidence.
        """
        copied: set[int] = set()

        def replace_record(seq, index, record):
            if seq not in copied:
                turns[seq] = {**turns[seq], "items": list(turns[seq]["items"])}
                copied.add(seq)
            item = turns[seq]["items"][index]
            turns[seq]["items"][index] = {**item, RETENTION_FIELD: record}

        wanted: dict[tuple[str, str], tuple[int, int, tuple[int, str | None], str | None]] = {}
        for seq, turn in list(turns.items()):
            # Only a finished turn's commit truncates the journal.
            if not isinstance(turn, dict) or turn.get("status") == "inProgress":
                continue
            for index, item in enumerate(turn.get("items") or []):
                record = item.get(RETENTION_FIELD) if isinstance(item, dict) else None
                if not (isinstance(record, dict) and record.get("omittedCharacters") and "storedBytes" not in record
                        and item.get("id") is not None and isinstance(record.get("characters"), int)):
                    continue
                promoted = dict(record)
                if promote_checkpoint(promoted):
                    # A handover checkpoint already holds every character of this finished output.
                    replace_record(seq, index, promoted)
                    continue
                wanted[(str(turn.get("id") or ""), str(item["id"]))] = (
                    seq, index, (record["characters"], record.get("contentSha256") or record.get(RECEIVED_DIGEST_FIELD)),
                    record.get(REVISION_FIELD))
        if not wanted or not self._has_nonempty_live(thread_id):
            return True
        sizes = self._write_journal_outputs(thread_id, {key: (*value[2], value[3]) for key, value in wanted.items()})
        for key, stored in sizes.items():
            seq, index, _, _ = wanted[key]
            replace_record(seq, index, mark_stored(dict(turns[seq]["items"][index][RETENTION_FIELD]), *stored))
        recovered = getattr(self, "outputs_recovered", None)
        if sizes and recovered is not None:
            # A live session records the published outputs too, so they are served while resident.
            recovered(thread_id, {key: (*stored, wanted[key][2][0], wanted[key][3]) for key, stored in sizes.items()})
        return len(sizes) == len(wanted)

    def recover_output(self, thread_id: str, turn_id: str, item_id: str, characters: int,
                       digest: str) -> int | None:
        """Publish an output stored only in kept journals; its size, or None.

        The journals moved aside and the live journal are read in bounded parts; an
        output is published only when its characters and SHA-256 match.
        """
        path = self.stored_output_path(thread_id, turn_id, item_id, digest)
        try:
            return path.stat().st_size  # Published already; the caller verifies it.
        except OSError:
            pass
        key = (str(turn_id), str(item_id))
        sizes = self._write_journal_outputs(thread_id, {key: (characters, digest)})
        return sizes[key][0] if key in sizes else None

    def recover_revision_output(self, thread_id: str, turn_id: str, item_id: str, characters: int,
                                revision: str) -> tuple[int, str] | None:
        """Publish an output whose record names no SHA-256 but the revision streamed; its size
        and SHA-256, or None. Published only when one stream of that revision is whole (see
        _write_journal_outputs_once), as when its turn ended."""
        key = (str(turn_id), str(item_id))
        return self._write_journal_outputs(thread_id, {key: (characters, None, revision)}).get(key)

    def _journal_files(self, thread_id: str) -> list[Path]:
        """The kept journals, oldest first, then the live journal: one stream of frames."""
        return [path for path, _ in self._journal_listing(thread_id)]

    def _journal_listing(self, thread_id: str) -> list[tuple[Path, tuple]]:
        """The kept journals and the live journal, each with its file identity, each file once.

        OSError other than a missing file: recovery must not proceed without a journal."""
        directory = self.directory_for(thread_id)
        kept = [*_listed(directory / OUTPUT_DIRECTORY, "journal-", ".jsonl"),
                *_listed(directory, "journal-", ".preserved.jsonl")]

        def stamp(path: Path) -> int:
            try:
                return int(path.name.split("-", 1)[1].split(".", 1)[0])
            except (IndexError, ValueError):
                return 0
        files, seen = [], set()
        for path in [*sorted(kept, key=stamp), directory / "live.jsonl"]:
            try:
                identity = _file_identity(os.stat(path))
            except FileNotFoundError:
                continue
            if identity in seen:
                continue  # Another name of a journal already read (a rotation that failed after linking it).
            seen.add(identity)
            files.append((path, identity))
        return files

    def _write_journal_outputs(self, thread_id: str,
                               wanted: dict[tuple[str, str], tuple]) -> dict[tuple[str, str], tuple[int, str]]:
        """Write the outputs of ``wanted`` items from journaled frames (see _write_journal_outputs_once).

        The journals are read again when one was moved aside or replaced while they were read;
        none is published when one cannot be read: without it, recovery could join revisions.
        """
        for _ in range(LIVE_READ_ATTEMPTS):
            try:
                return self._write_journal_outputs_once(thread_id, wanted)
            except _JournalsChanged:
                continue
            except OSError:
                logging.getLogger(__name__).exception("Could not read the journals of %s", thread_id)
                return {}
        return {}

    def _write_journal_outputs_once(self, thread_id: str,
                                    wanted: dict[tuple[str, str], tuple]) -> dict[tuple[str, str], tuple[int, str]]:
        """Write the outputs of ``wanted`` items from journaled frames; return published sizes and SHA-256.

        ``wanted`` names each output's character count, its SHA-256 when known and,
        optionally, its output revision; a reconstruction is published only when they
        match (the revision its latest delta names, see _delta_revision). Without a SHA-256 only a
        stream the journal holds from its ``item/started`` frame, made of deltas alone,
        is published: a complete value, or deltas without their start, may belong to
        another revision of the same length. So may a stream continued past a checkpoint
        showing the item shortened as a revision other than its latest delta names: without a
        SHA-256 the display cannot tell revisions apart.
        """
        writers: dict[tuple[str, str], OutputFile] = {}
        counts: dict[tuple[str, str], int] = {}
        # Items whose reconstruction begins with a complete value rather than streamed deltas.
        complete_values: set[tuple[str, str]] = set()
        # Items whose evidence parts have not yet reached the total characters they declare.
        declared: dict[tuple[str, str], int] = {}
        # Items whose stream the journal holds from its item/started frame.
        started: set[tuple[str, str]] = set()
        # Items whose stream continued past a checkpoint showing another revision shortened.
        crossed: set[tuple[str, str]] = set()
        # The output revision the latest delta of each stream names.
        revisions: dict[tuple[str, str], str | None] = {}

        # Published outputs; later revisions of the same item are not read.
        sizes: dict[tuple[str, str], tuple[int, str]] = {}

        def publish(key, *, last=False) -> None:
            """Publish the reconstruction of ``key`` if it is complete and matches. Without a
            SHA-256 only the item's ``last`` stream is: an earlier one, replaced by a later
            start, may be another revision of the same length."""
            writer = writers.pop(key, None)
            if writer is None:
                return
            characters, expected, *named = wanted[key]
            if expected is None and not last:
                writer.abandon()
                return
            revision = named[0] if named else None
            if expected is None and revision is not None and revisions.get(key) != revision:
                writer.abandon()  # Another revision of the output, which may have the same length.
                return
            if counts.get(key) == characters and key not in declared \
                    and (expected is not None
                         or (key in started and key not in complete_values and key not in crossed)):
                digest = writer.digest() if expected is not None else None
                if expected is None or (digest is not None and digest.hex() == expected):
                    try:
                        sizes[key] = writer.finish()
                        return
                    except OSError:
                        return
            writer.abandon()

        def invalidate(key):
            publish(key)  # A matching revision that ended before this frame is kept.
            counts[key] = None
            declared.pop(key, None)
        # Writers holding buffered bytes since the last budgeted flush.
        buffering: set[tuple[str, str]] = set()
        # Buffered characters across all writers; every writer is flushed past this budget.
        buffered = [0]

        def written(key, text):
            buffering.add(key)
            buffered[0] += len(text)
            if buffered[0] >= JOURNAL_RECOVERY_BUFFER_CHARACTERS:
                # Descriptors are released so many outputs never hold many open files.
                for name in buffering:
                    if name in writers:
                        writers[name].release()
                buffering.clear()
                buffered[0] = 0

        def restart(key, text, *, complete=True, superseded=False):
            if superseded and key in writers:
                writers.pop(key).abandon()  # Not the item's output where this state begins.
            publish(key)  # A matching revision that ended before this one began is kept.
            writers[key] = OutputFile(self.output_path(thread_id, *key))
            writers[key].write(text)
            counts[key] = len(text)
            declared.pop(key, None)
            started.discard(key)
            crossed.discard(key)
            revisions.pop(key, None)
            if complete:
                complete_values.add(key)
            else:
                complete_values.discard(key)

        current_turn = ""
        # A long line is decoded only when it names a wanted item and that item's turn; others
        # are passed over in bounded reads (see _journal_frames).
        pairs = [(_identifier_needles(turn_id), _identifier_needles(item_id)) for turn_id, item_id in wanted]
        needles = tuple({needle for pair in pairs for names in pair for needle in names})

        def admit(found: set) -> bool:
            return any(not found.isdisjoint(turn) and not found.isdisjoint(item) for turn, item in pairs)
        try:
            def recover(entry):
                return self._recover_entry(entry, current_turn, wanted, sizes, writers, counts, declared,
                                           started, restart, invalidate, written, crossed, revisions)
            listing = self._journal_listing(thread_id)
            # Every journal read stays open until the listing is compared again: a closed,
            # replaced journal's inode number can be reused (as on Linux) by its replacement.
            with contextlib.ExitStack() as held:
                for path, identity in listing:
                    try:
                        journal = held.enter_context(open(path, "rb"))
                    except FileNotFoundError:
                        raise _JournalsChanged() from None
                    if _file_identity(os.fstat(journal.fileno())) != identity:
                        raise _JournalsChanged()  # Replaced between the listing and the open.
                    # A checkpoint reflects the recovery lines after it (frames whose writes
                    # failed before it was written): they are applied first.
                    checkpoint = None
                    for entry in _journal_frames(journal, evidence=True, needles=needles, admit=admit):
                        if len(sizes) == len(wanted):
                            break
                        if checkpoint is not None and not entry.get("journalRecovery"):
                            current_turn, checkpoint = recover(checkpoint), None
                        if entry.get("journalCheckpoint"):
                            checkpoint = entry
                            continue
                        current_turn = recover(entry)
                    if checkpoint is not None and len(sizes) < len(wanted):
                        current_turn = recover(checkpoint)
                if self._journal_listing(thread_id) != listing:
                    # A save moved a journal aside or replaced it meanwhile: what was read may lack frames.
                    raise _JournalsChanged()
            for key in list(writers):
                publish(key, last=True)
            return sizes
        finally:
            for writer in writers.values():
                if not writer.closed:
                    writer.abandon()

    @staticmethod
    def _recover_entry(entry, current_turn, wanted, sizes, writers, counts, declared, started,
                       restart, invalidate, written, crossed, revisions) -> str:
        """Apply one journal line to output recovery; return the turn later frames continue."""
        if entry.get("journalRecovery"):
            # A frame whose write failed, or the checkpoint before the first such frame; the
            # checkpoint it follows reflects them (and is applied after them).
            frame = entry.get("frame")
            if not isinstance(frame, dict) or frame.get("journalEvidence"):
                return current_turn
            return TranscriptStore._recover_entry(frame, current_turn, wanted, sizes, writers, counts, declared,
                                                  started, restart, invalidate, written, crossed, revisions)
        if entry.get("journalCheckpoint"):
            # A turn as it was before the frames that follow. An item whose output the checkpoint
            # holds exactly (none, or not shortened) begins its stream here, replacing any being
            # recovered: that is not the item's output at this point. A shortened display does
            # not, and a stream continues past it.
            for turn in entry.get("turns") or []:
                if not isinstance(turn, dict):
                    continue
                for item in turn.get("items") or []:
                    key = (str(turn.get("id") or ""), str(item.get("id"))) if isinstance(item, dict) else None
                    record = item.get(RETENTION_FIELD) if isinstance(item, dict) else None
                    if key in writers and record is not None and (
                            not isinstance(record, dict) or record.get(REVISION_FIELD) is None
                            or record.get(REVISION_FIELD) != revisions.get(key)):
                        # Shortened as some revision this stream may not be: without a SHA-256
                        # its display cannot tell them apart.
                        crossed.add(key)
                    if key not in wanted or key in sizes or item.get(RETENTION_FIELD) is not None:
                        continue
                    values = [item.get(field) for field in RETAINED_FIELDS if isinstance(item.get(field), str)]
                    if len(values) > 1 or any(field in item and not isinstance(item.get(field), (str, type(None)))
                                              for field in RETAINED_FIELDS):
                        continue
                    text = values[0] if values else ""
                    restart(key, text, complete=False, superseded=True)
                    started.add(key)
                    if text:
                        written(key, text)
            return current_turn
        if entry.get("journalEvidence"):
            # One bounded part of a complete output stored nowhere else.
            key = (str(entry.get("turn") or ""), str(entry.get("item")))
            text, offset = entry.get("text"), entry.get("offset")
            total = entry.get("characters")
            if key not in wanted or key in sizes or not isinstance(text, str) or not isinstance(offset, int):
                return current_turn
            if offset == 0 and isinstance(total, int):
                restart(key, text)
                declared[key] = total
            elif key in declared and counts.get(key) == offset:
                writers[key].write(text)
                counts[key] += len(text)
            else:
                invalidate(key)
                return current_turn
            written(key, text)
            if counts[key] == declared[key]:
                declared.pop(key)
            return current_turn
        payload = entry
        if "stream" in entry and "data" in entry:
            if entry.get("stream") != "stdout" or not isinstance(entry["data"], str):
                return current_turn
            try:
                payload = json.loads(entry["data"])
            except ValueError:
                return current_turn
        if not isinstance(payload, dict) or not isinstance(payload.get("params"), dict):
            return current_turn
        method, params = payload.get("method"), payload["params"]
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else None
        current_turn = str(params.get("turnId") or (turn or {}).get("id") or current_turn)
        if method == "item/commandExecution/outputDelta" and isinstance(params.get("delta"), str):
            key = (current_turn, str(params.get("itemId")))
            if key not in wanted or key in sizes:
                return current_turn
            if key in declared:
                invalidate(key)  # The parts of a complete value ended before their total.
            if counts.get(key, 0) is not None:
                if key not in writers:
                    restart(key, "", complete=False)
                revisions[key] = _delta_revision(entry, revisions.get(key))
                writers[key].write(params["delta"])
                counts[key] += len(params["delta"])
                written(key, params["delta"])
            return current_turn
        items = [params["item"]] if isinstance(params.get("item"), dict) else []
        items += [item for item in (turn or {}).get("items") or [] if isinstance(item, dict)]
        for item in items:
            key = (current_turn, str(item.get("id")))
            if key not in wanted or key in sizes or (params.get("outputRefresh") and key in writers):
                continue
            if method == "item/started" and not any(
                    isinstance(item.get(field), str) and item[field] for field in RETAINED_FIELDS):
                # The stream begins here, before any output.
                if key in declared:
                    invalidate(key)
                restart(key, "", complete=False)
                started.add(key)
                continue
            for field in RETAINED_FIELDS:
                value = item.get(field)
                if isinstance(value, str) and is_display(item, value):
                    record = item.get(RETENTION_FIELD)
                    if isinstance(record, dict) and "contentSha256" in record and "storedBytes" not in record:
                        # The display of a complete value that could not be stored: its
                        # evidence line holds the value, and its digest is checked.
                        break
                    # A shortened frame superseded the stream; the journal cannot supply it.
                    invalidate(key)
                    break
                if isinstance(value, str):
                    # A complete value in a frame supersedes everything before it.
                    restart(key, value)
                    written(key, value)
                    break
        return current_turn

    def _retained(self, thread_id: str, turn, *, reading: bool = True):
        """Shorten an oversized saved turn, first writing its complete outputs once.

        A reader never replaces an existing output file: a newer revision may have written it.
        """
        if not oversized(turn):
            return turn
        return retain_turn(turn, lambda turn_id, item_id, text: self.store_output(
            thread_id, turn_id, item_id, text, keep_existing=reading))

    # ------------------------------------------------------------------
    # Live journal (live.jsonl)
    #
    # Fault handling follows the storage fault contract in output_retention: an entry
    # whose write fails is carried in memory (bounded by LIVE_CARRIED_BYTES) and written
    # with the next new journal, whose checkpoint reflects it. A save commits only once
    # that journal is written (rows are never ahead of the journal a reader merges over
    # them); it is retried with the persistence worker's delay. Consecutive failed new
    # journals are retried as the carried bytes double or, with a delay that doubles too,
    # time passes (see LIVE_RETRY_SECONDS). Output recovery publishes nothing it cannot
    # verify: a journal it cannot list, examine or read makes it publish nothing rather
    # than join revisions, and a later download request tries again.
    # ------------------------------------------------------------------

    def _journal(self, thread_id: str) -> _LiveJournal:
        """The thread's journal writer; under _live_lock."""
        journal = self._journals.get(thread_id)
        if journal is None:
            journal = self._journals[thread_id] = _LiveJournal()
        return journal

    def journal_needs_checkpoint(self, thread_id: str, turn_id: str | None) -> bool:
        """Whether the next frame of ``turn_id`` is journaled after a checkpoint of its turn.

        Called under the session lock before the frame is applied, without I/O; the caller
        then passes the turn as it is before the frame to journal_live.
        """
        if not thread_id or not turn_id:
            return False
        with self._live_lock:
            journal = self._journals.get(thread_id)
            return (journal is None or journal.state != "current" or self._behind(journal)
                    or str(turn_id) not in journal.present)

    def journal_live(self, thread_id: str, frame: dict, *, state, before=None, outputs=()) -> None:
        """Queue a frame just applied to the conversation's history, in application order.

        Called under the lock that orders the conversation's application (the session
        lock), after the frame is applied, without I/O; drain_live writes it.
        ``state(turn_ids)`` returns copies of those turns as they are now, or with None every
        unfinished turn and the last turn. ``before`` holds the frame's turn as it was before
        the frame (an empty list when the turn did not exist), when journal_needs_checkpoint
        said so. ``outputs`` are (turn, item, complete output) stored nowhere else; their
        evidence lines are written before the frame.

        A turn the journal does not yet hold is journaled as a checkpoint of its state before
        the frame, followed by the frame itself, so the journal keeps the frame's raw content
        and output recovery sees where a stream began. A journal that is absent, of an earlier
        version, or behind after a failed write is replaced by a new one beginning that way.
        """
        turn_id = _frame_turn_id(frame)
        if not thread_id or not turn_id:
            return
        observed = round(time.time(), 3)
        outputs = tuple(outputs)
        line = _encode_line({**frame, "observed_at": observed})
        with self._live_lock:
            journal = self._journal(thread_id)
            replace = journal.state != "current" or self._behind(journal)
            if before is None and (replace or turn_id not in journal.present):
                if not replace:
                    # Present when the caller asked; queued as is.
                    journal.present.add(turn_id)
                else:
                    # The journal fell behind after the caller asked: the next save, or the
                    # next frame, starts a new journal from the session's state.
                    journal.queued += 1
                    journal.queue.append((journal.queued, "append", line, outputs, False))
                    journal.changed[turn_id] = journal.queued
                    return
            if replace:
                # A new journal holding the turns it must; the frame's turn as before the frame.
                earlier = journal.state != "current"
                self._queue_rotation_locked(journal, set(journal.changed), state, outputs,
                                            earlier=earlier, keep=True, before=(turn_id, before), frame=line)
                return
            lines = []
            if turn_id not in journal.present:
                if before:
                    lines.append(_encode_line({"journalCheckpoint": True, "observed_at": observed, "turns": before}))
                journal.present.add(turn_id)
            lines.append(line)
            data = b"".join(lines)
            journal.queued += 1
            journal.queue.append((journal.queued, "append", data, outputs, False))
            journal.bytes += len(data) + sum(len(text) for _, _, text in outputs)
            journal.frames += 1
            journal.changed[turn_id] = journal.queued

    def _queue_rotation_locked(self, journal: _LiveJournal, turn_ids: set, state, outputs=(), *,
                               earlier: bool = False, keep: bool = False, before=None,
                               frame: bytes = b"") -> None:
        """Queue a new journal whose checkpoint holds ``turn_ids`` as ``state`` returns them now
        (with ``earlier``, also every unfinished turn and the last turn); under _live_lock.

        ``before`` is (turn id, its turns before ``frame``): that turn is held as it was
        before the frame, which follows the checkpoint.
        """
        skip = {before[0]} if before is not None else set()
        turns = state(set(turn_ids) - skip)
        if earlier:
            turns = _unique_turns(state(None) + turns)
        turns = [turn for turn in turns if str(turn.get("id")) not in skip]
        if before is not None:
            turns += list(before[1] or ())
        line = _encode_line({"journalCheckpoint": True, "observed_at": round(time.time(), 3), "turns": turns})
        journal.queued += 1
        journal.queue.append((journal.queued, "rotate", line + frame, tuple(outputs), keep))
        journal.present = {str(turn["id"]) for turn in turns if isinstance(turn, dict) and turn.get("id")}
        journal.present |= skip
        journal.changed = {turn_id: journal.queued for turn_id in journal.present}
        journal.state, journal.bytes = "current", len(line) + len(frame)
        # A failed write stays recorded until this journal is written (see drain_live).
        journal.repair = journal.queued if journal.failed is not None else None
        journal.checkpoint, journal.frames = len(line), 1 if frame else 0

    def rewind_live(self, thread_id: str, *, state) -> None:
        """Replace the journal's unsaved turns with ``state``'s copies, after the session undid
        frames it had journaled (a failed projected commit); under the session lock."""
        with self._live_lock:
            journal = self._journals.get(thread_id)
            if journal is not None and journal.state == "current":
                self._queue_rotation_locked(journal, set(journal.changed), state)

    def live_mark(self, thread_id: str, state=None) -> int:
        """The number of the conversation's last queued journal entry; under the session lock.

        A save snapshot taken under that lock reflects every entry through it. A journal
        behind after a failed write is first replaced by one holding ``state``'s turns, so
        the save commits only once a journal reflecting it is written.
        """
        with self._live_lock:
            journal = self._journals.get(thread_id)
            if journal is None:
                return 0
            if state is not None and journal.state == "current" and self._behind(journal, saving=True):
                self._queue_rotation_locked(journal, set(journal.changed), state, keep=True)
            return journal.queued

    @staticmethod
    def _flushed(journal: _LiveJournal, mark: int) -> bool:
        """Whether every entry through ``mark`` is written; under _live_lock."""
        return journal.written >= mark and (journal.failed is None or journal.failed > mark)

    @staticmethod
    def _behind(journal: _LiveJournal, saving: bool = False) -> bool:
        """Whether a write failed and no new journal is queued to hold what it missed, and one
        may be queued: by a save (retried with its own delay), or once enough is carried or
        enough time has passed (see LIVE_RETRY_SECONDS)."""
        return journal.failed is not None and journal.repair is None and (
            saving or journal.carried_bytes >= journal.retry_bytes or time.monotonic() >= journal.retry_at)

    @staticmethod
    def _unreachable(journal: _LiveJournal, mark: int) -> bool:
        """Whether no queued entry will make the journal hold every entry through ``mark``."""
        return journal.failed is not None and journal.failed <= mark \
            and (journal.repair is None or journal.repair > mark)

    def flush_live(self, thread_id: str, mark: int, *, wait: float | None = None) -> bool:
        """Whether the journal holds every entry through ``mark``.

        With ``wait`` None the caller writes queued entries itself (the applying thread).
        Otherwise the journal writer writes them and the caller waits at most ``wait``
        seconds, so a stalled journal never holds a shared worker.
        """
        with self._live_lock:
            journal = self._journals.get(thread_id)
            if journal is None or self._flushed(journal, mark):
                return True
            if self._unreachable(journal, mark):
                return False  # Written only by a new journal; see live_mark.
        if wait is None:
            self.drain_live(thread_id)
            with self._live_lock:
                return self._flushed(journal, mark)
        deadline = time.monotonic() + wait
        self.request_drain(thread_id)
        with self._live_written:
            while not self._flushed(journal, mark):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._unreachable(journal, mark):
                    return False
                self._live_written.wait(remaining)
            return True

    def settle_live(self, thread_id: str, mark: int, *, state, keep: bool = False) -> None:
        """Record that committed rows reflect the journal's entries through ``mark``.

        Called under the session lock after the commit, without I/O (the caller examined
        the journal first); the journal writer performs what it queues. Turns changed by no
        later entry are saved; a journal whose turns are all saved is retired (moved aside
        when ``keep`` or when it holds evidence, else removed). A large journal, or one with
        many frames after its checkpoint that need not be kept, is replaced by one holding
        only the turns changed since, as ``state`` returns them now.
        """
        with self._live_lock:
            journal = self._journal(thread_id)
            journal.changed = {turn_id: number for turn_id, number in journal.changed.items() if number > mark}
            if journal.state == "earlier" and not journal.changed:
                # An earlier version's journal holds frames applied after its rows were saved;
                # the session's history read it, so the rows now reflect it. It is kept: its
                # frames may hold the only copy of an output.
                journal.queued += 1
                journal.queue.append((journal.queued, "retire", b"", (), True))
                journal.state = "absent"
                return
            if journal.state != "current" or journal.failed is not None:
                return  # The next frame or save starts a new journal, or one is queued.
            if not journal.changed:
                journal.queued += 1
                journal.queue.append((journal.queued, "retire", b"", (), keep))
                journal.state, journal.present, journal.bytes = "absent", set(), 0
                journal.checkpoint = journal.frames = 0
            elif journal.bytes >= LIVE_ROTATION_BYTES or (
                    not keep and journal.frames >= LIVE_REPLAY_FRAMES and journal.bytes >= 2 * journal.checkpoint):
                self._queue_rotation_locked(journal, set(journal.changed), state, keep=keep)

    def request_drain(self, thread_id: str) -> None:
        """Have the journal writer thread write the conversation's queued entries."""
        start = None
        with self._live_lock:
            journal = self._journals.get(thread_id)
            if journal is None or (not journal.queue and journal.written >= journal.queued):
                return
            self._drain_requests[thread_id] = None
            if self._drain_thread is None:
                start = self._drain_thread = threading.Thread(
                    target=self._drain_requested, name="live-journal-writer", daemon=True)
        if start is not None:
            start.start()

    def _drain_requested(self) -> None:
        """The journal writer: write requested conversations' entries, then exit when idle."""
        while True:
            with self._live_lock:
                if not self._drain_requests:
                    self._drain_thread = None
                    return
                thread_id = next(iter(self._drain_requests))
                del self._drain_requests[thread_id]
            try:
                self.drain_live(thread_id)
            except Exception:
                logging.getLogger(__name__).exception("Could not write the live journal of %s", thread_id)

    def drain_live(self, thread_id: str, *, wait: float | None = None) -> bool:
        """Write the conversation's queued journal entries in order; whether none remain.

        Call it without holding the session lock. ``wait`` bounds the wait for another
        writer of the conversation (None: unbounded); that writer then writes them.

        After a write fails, later frames are not written to that journal (it lacks a frame
        they follow); the next new journal holds their turns, and their evidence.
        """
        with self._live_lock:
            journal = self._journals.get(thread_id)
            if journal is None or (not journal.queue and journal.written >= journal.queued):
                return True  # Nothing queued or being written.
        append_lock = self._live_append_lock(thread_id)
        if not append_lock.acquire(timeout=-1 if wait is None else wait):
            return False
        failures: list[int] = []
        try:
            while True:
                with self._live_lock:
                    journal = self._journals.get(thread_id)
                    if journal is None or not journal.queue:
                        return True
                    entries = list(journal.queue)
                    journal.queue.clear()
                    failed = journal.failed
                verified = False  # The descriptor's identity is checked once per batch.
                for number, kind, line, outputs, keep in entries:
                    try:
                        if kind == "append":
                            if failed is not None:
                                self._carry(journal, outputs, line)  # Written with the next journal.
                            else:
                                self._append_entry(thread_id, journal, line, outputs, verified)
                                verified = True
                        elif kind == "rotate":
                            self._rotate_live(thread_id, journal, line,
                                              (*journal.carried.values(), *outputs), keep,
                                              recovery=journal.carried_lines)
                            journal.carried.clear()
                            journal.carried_lines.clear()
                            journal.carried_bytes = journal.retry_bytes = journal.failed_rotations = 0
                            journal.retry_at = 0.0
                            failed = None
                        else:
                            self._retire_live(thread_id, journal, keep)
                        if kind != "append":
                            verified = False
                    except OSError:
                        verified = False
                        logging.getLogger(__name__).exception("Could not write the live journal of %s", thread_id)
                        if kind != "retire":
                            failed = number if failed is None else failed
                            # A new journal's frame too (its checkpoint lines are not carried).
                            self._carry(journal, outputs, line)
                        if kind == "rotate":
                            # One failure is retried by the next frame; consecutive ones once the
                            # carried bytes have doubled, as each attempt encodes what it carries.
                            journal.failed_rotations += 1
                            journal.retry_bytes = 2 * journal.carried_bytes if journal.failed_rotations > 1 else 0
                            journal.retry_at = time.monotonic() + LIVE_RETRY_SECONDS * (
                                1 << min(journal.failed_rotations - 1, 30))
                    if failed is not None and failed == number and kind != "retire":
                        failures.append(number)
                    with self._live_written:
                        if failed is None and journal.failed is not None and journal.failed < number:
                            journal.failed = None  # A new journal holds everything before it.
                        elif failed is not None and (journal.failed is None or journal.failed > failed):
                            journal.failed = failed
                        if kind == "rotate" and journal.repair is not None and journal.repair <= number:
                            journal.repair = None  # Written, or failed: then a new one is queued.
                        journal.written = number
                        self._live_written.notify_all()
        finally:
            append_lock.release()
            if failures and self.live_failed is not None:
                # The session saves soon, which first writes a new journal (see live_mark).
                try:
                    self.live_failed(thread_id)
                except Exception:
                    logging.getLogger(__name__).exception("Could not schedule a new live journal")

    @staticmethod
    def _carry(journal: _LiveJournal, outputs, line: bytes = b"") -> None:
        """Hold an unwritten entry's outputs and frames for the next new journal, within
        LIVE_CARRIED_BYTES (the oldest are dropped past it)."""
        for output in outputs:
            previous = journal.carried.pop(tuple(output[:2]), None)  # Kept in order of the latest revision.
            if previous is not None:
                journal.carried_bytes -= sys.getsizeof(previous[2])
            journal.carried[tuple(output[:2])] = output
            journal.carried_bytes += sys.getsizeof(output[2])  # Memory held: up to 4 bytes a character.
        if line:
            # Frames, and the output items of the checkpoint before the first: where an output's
            # stream begins. Later checkpoints of failed new journals are rebuilt by the next one.
            first = not journal.carried_lines
            parts = []
            for frame in line.split(b"\n"):
                if not frame.startswith(JOURNAL_CHECKPOINT_PREFIX):
                    parts.append(frame + b"\n" if frame else b"")
                elif first:
                    seed = _output_checkpoint(frame)
                    if seed:
                        journal.carried_lines.append(seed)  # Separately: the oldest is dropped first.
                        journal.carried_bytes += len(seed)
            line = b"".join(parts)
            if line:
                journal.carried_lines.append(line)
                journal.carried_bytes += len(line)
        while journal.carried_bytes > LIVE_CARRIED_BYTES and (journal.carried_lines or journal.carried):
            if journal.carried_lines:
                journal.carried_bytes -= len(journal.carried_lines.popleft())
            else:
                journal.carried_bytes -= sys.getsizeof(journal.carried.pop(next(iter(journal.carried)))[2])
            logging.getLogger(__name__).warning(
                "Dropped journal content held after failed writes beyond %d bytes", LIVE_CARRIED_BYTES)

    def drain_all_live(self) -> None:
        """Write every conversation's queued journal entries (before a handover or shutdown),
        and wait for those the journal writer has taken but not yet finished."""
        with self._live_lock:
            pending = [thread_id for thread_id, journal in self._journals.items()
                       if journal.queue or journal.written < journal.queued]
        for thread_id in pending:
            self.drain_live(thread_id)

    def examine_live(self, thread_id: str) -> None:
        """Learn, once, whether the conversation's journal is absent, this version's or an
        earlier version's. Callers do so before taking the session lock; a journal not yet
        examined when a frame is journaled is replaced by a new one, and kept."""
        with self._live_lock:
            journal = self._journal(thread_id)
            if journal.state is not None:
                return
        examined = self._examine_live(thread_id)
        with self._live_lock:
            if journal.state is None:
                journal.state = examined

    def _examine_live(self, thread_id: str) -> str:
        """Whether the journal is absent, this version's or an earlier version's. New journals
        a stopped process staged and never put in place are removed."""
        _remove_abandoned_staging(self.directory_for(thread_id))
        try:
            with open(self.directory_for(thread_id) / "live.jsonl", "rb") as live:
                head = live.read(len(JOURNAL_CHECKPOINT_PREFIX))
        except FileNotFoundError:
            return "absent"
        except OSError:
            return "earlier"  # Replaced by a new journal; moved aside, never removed.
        if not head:
            return "absent"
        return "current" if head == JOURNAL_CHECKPOINT_PREFIX else "earlier"

    def _live_append_lock(self, thread_id: str) -> threading.Lock:
        with self._live_lock:
            return self._live_append_locks.setdefault(thread_id, threading.Lock())

    @staticmethod
    def _evidence_lines(outputs, observed: float):
        """Encoded evidence lines, one bounded part at a time."""
        for turn_id, item_id, text in outputs:
            for offset in range(0, len(text), EVIDENCE_CHUNK_CHARACTERS):
                yield _encode_line({"journalEvidence": True, "observed_at": observed, "turn": turn_id,
                                    "item": item_id, "characters": len(text), "offset": offset,
                                    "text": text[offset:offset + EVIDENCE_CHUNK_CHARACTERS]})

    def _append_entry(self, thread_id: str, journal: _LiveJournal, line: bytes, outputs,
                      verified: bool = False, recovery=()) -> None:
        """Append the entry (see _write_entry); under the append lock.

        An entry of several pieces that fails is removed whole (the journal is truncated to
        where it began), so a retry never writes any of its pieces twice.
        """
        fd = self._live_descriptor(thread_id, journal, verified)
        try:
            start = os.fstat(fd).st_size if recovery or outputs or line.startswith(JOURNAL_CHECKPOINT_PREFIX) \
                else None
            try:
                self._write_entry(journal, fd, line, outputs, recovery)
            except OSError:
                if start is not None:
                    try:
                        os.ftruncate(fd, start)
                        journal.torn = False
                    except OSError:
                        pass
                raise
        finally:
            if self._live_closed:
                self._release_descriptor(journal)

    def _write_entry(self, journal: _LiveJournal, fd: int, line: bytes, outputs, recovery=()) -> None:
        """Write an entry: its checkpoint lines; recovery lines holding the raw frames they
        reflect whose writes failed (see _carry); the evidence of its outputs; its frame.

        Each piece is written in turn, so a failing disk fails on the first; what is carried
        is never re-encoded as one buffer.
        """
        split = 0  # The entry's leading checkpoint lines, possibly all of it.
        while line.startswith(JOURNAL_CHECKPOINT_PREFIX, split):
            split = line.index(b"\n", split) + 1
        if split:
            self._write_live(journal, fd, line[:split])
        for entry in recovery:
            for frame in entry.split(b"\n"):
                if frame:
                    self._write_live(journal, fd, JOURNAL_RECOVERY_PREFIX + b'true,"frame":' + frame + b"}\n")
        if outputs:
            journal.evidence = True  # Recorded first: kept even if a later part fails.
            # Encoded one part at a time, after the checkpoint and before the frame that displays them.
            for evidence in self._evidence_lines(outputs, round(time.time(), 3)):
                self._write_live(journal, fd, evidence)
        if line[split:]:
            self._write_live(journal, fd, line[split:])

    def _live_descriptor(self, thread_id: str, journal: _LiveJournal, verified: bool = False) -> int:
        """The journal's descriptor, once it is known to still be the conversation's journal.

        ``verified``: the descriptor was checked earlier in the same batch of entries.

        Never created here: a journal begins with the checkpoint _rotate_live writes. A
        missing, emptied, or replaced journal (by another process) fails the write, and the
        next new journal holds what it missed.
        """
        path = journal.path
        if path is None:
            path = journal.path = str(self.directory_for(thread_id) / "live.jsonl")
        fd = journal.fd
        if fd is not None:
            if verified:
                return fd
            try:
                # The descriptor's identity was recorded when it was opened (or staged).
                if _file_identity(os.stat(path)) == journal.identity:
                    return fd
            except FileNotFoundError:
                pass
            self._release_descriptor(journal)
            raise FileNotFoundError("The live journal was replaced by another process.")
        fd = os.open(path, os.O_RDWR | os.O_APPEND)
        try:
            status = os.fstat(fd)
            if not status.st_size:
                raise FileNotFoundError("The live journal was emptied.")
            if journal.identity is not None and journal.identity != _file_identity(status):
                raise FileNotFoundError("The live journal was replaced by another process.")
            # Left by an earlier process or a failed write.
            journal.torn = os.pread(fd, 1, status.st_size - 1) != b"\n"
        except OSError:
            os.close(fd)
            raise
        journal.fd, journal.identity = fd, _file_identity(status)
        return fd

    @staticmethod
    def _release_descriptor(journal: _LiveJournal) -> None:
        fd, journal.fd = journal.fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    @staticmethod
    def _write_live(journal: _LiveJournal, fd: int, data: bytes) -> None:
        if journal.torn:
            data = b"\n" + data  # A later line is never joined to an unfinished one.
        view = memoryview(data)
        try:
            while view:
                view = view[os.write(fd, view):]
        except OSError:
            journal.torn = True
            raise
        journal.torn = False

    def _rotate_live(self, thread_id: str, journal: _LiveJournal, line: bytes, outputs, keep: bool,
                     recovery=()) -> None:
        """Start a new journal with a checkpoint line; under the append lock.

        The previous journal is moved aside when it holds evidence or ``keep``, or when it
        is not this journal's file (another process wrote it); when it cannot be, the
        checkpoint is appended to it instead, which readers apply the same way.
        """
        directory = self.directory_for(thread_id)
        directory.mkdir(parents=True, exist_ok=True)
        live = directory / "live.jsonl"
        self._release_descriptor(journal)
        aside = self._set_aside(thread_id, journal, keep, link=True)
        if aside is not None:
            staged = directory / f"live.jsonl.{os.getpid()}.{uuid.uuid4().hex}.new"
            try:
                fd = os.open(staged, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
            except OSError:
                if aside is not True:
                    self._remove_link(aside, live)
                raise
            try:
                journal.torn = False
                self._write_entry(journal, fd, line, outputs, recovery)
                identity = _file_identity(os.fstat(fd))
                os.replace(staged, live)
            except OSError:
                os.close(fd)
                try:
                    staged.unlink()
                except OSError:
                    pass
                if aside is not True:
                    self._remove_link(aside, live)  # The live journal still holds what it names.
                if not live.exists():
                    raise
                # Written but not put in place: the checkpoint is appended to the journal instead.
                logging.getLogger(__name__).warning("Could not replace the live journal of %s; appending", thread_id)
            else:
                journal.evidence, journal.identity = bool(outputs), identity
                if self._live_closed:
                    os.close(fd)
                else:
                    journal.fd = fd
                return
        # Readers apply a checkpoint anywhere in a journal; continue the one in place.
        journal.identity = None
        self._append_entry(thread_id, journal, line, outputs, recovery=recovery)

    @staticmethod
    def _remove_link(link: Path, live: Path) -> None:
        """Remove a second name of the live journal made for a replacement that failed."""
        try:
            if _file_identity(os.stat(link)) == _file_identity(os.stat(live)):
                os.unlink(link)
        except OSError:
            pass  # Recovery reads each journal once (see _journal_files).

    def _retire_live(self, thread_id: str, journal: _LiveJournal, keep: bool) -> None:
        """Remove the journal whose turns committed rows all reflect, or move it aside.

        A journal kept (``keep`` or holding evidence) is renamed directly beside the outputs,
        where recovery reads it. Only this journal's own file is retired: a file another
        process wrote since is renamed back, or kept beside the outputs if it cannot be.
        """
        self._release_descriptor(journal)
        directory = self.directory_for(thread_id)
        live = directory / "live.jsonl"
        kept = keep or bool(journal.evidence)
        if journal.identity is not None:
            try:
                if _file_identity(os.stat(live)) != journal.identity:
                    # Another process's journal (it started one since): left alone.
                    with self._live_lock:
                        journal.state = None  # Examined again when next needed.
                    journal.identity = None
                    return
            except FileNotFoundError:
                journal.identity, journal.evidence = None, False
                return
            except OSError:
                pass  # Verified after the rename below.
        try:
            target = self._move_aside(live) if kept else \
                directory / f"live.jsonl.{os.getpid()}.{uuid.uuid4().hex}.retired"
            if target is not None and not kept:
                os.rename(live, target)
        except FileNotFoundError:
            target = False
        except OSError:
            target = None
        if target is False:
            journal.identity, journal.evidence = None, False
            return
        if target is None and kept and journal.identity is None:
            # An earlier version's journal (never this process's file): left in place, its
            # frames would be applied again onto rows that already reflect them.
            target = self._copy_aside(live, directory / OUTPUT_DIRECTORY / f"journal-{self._archive_stamp(directory)}.jsonl")
            if target is None:
                try:
                    # Neither moved nor copied aside: removed. The rows reflect it; only the
                    # complete download of an output it alone holds becomes unavailable.
                    live.unlink()
                    logging.getLogger(__name__).warning(
                        "Removed the live journal of %s, which could not be kept", thread_id)
                    target = False
                except FileNotFoundError:
                    target = False
                except OSError:
                    pass
        if target is False:
            journal.identity, journal.evidence = None, False
            return
        if target is None:
            with self._live_lock:
                # Kept in place: later frames continue this process's journal; another's is
                # examined again when next needed.
                journal.state = "current" if journal.identity is not None else None
            return
        try:
            identity = _file_identity(os.stat(target))
        except OSError:
            identity = None
        if journal.identity is not None and identity != journal.identity:
            # Another process's journal: restored unless that process started a new one.
            try:
                os.link(target, live)
                os.unlink(target)
            except OSError:
                if not kept:
                    self._move_aside(target)
            with self._live_lock:
                journal.state = None  # Examined again when next needed.
            journal.identity = None
            return
        if not kept:
            if journal.evidence is None and self._file_holds_evidence(target):
                self._move_aside(target)
            else:
                target.unlink(missing_ok=True)
        journal.identity, journal.evidence = None, False

    @staticmethod
    def _file_holds_evidence(path: Path) -> bool:
        try:
            with open(path, "rb") as existing:
                return _holds_evidence(existing)
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def _move_aside(self, path: Path, *, link: bool = False) -> Path | None:
        """Move (or link) a journal file beside the outputs, where recovery reads it; where it
        went, or None when it could not be. FileNotFoundError when ``path`` is gone."""
        directory = path.parent
        stamp = self._archive_stamp(directory)
        for destination in (directory / OUTPUT_DIRECTORY / f"journal-{stamp}.jsonl",
                            directory / f"journal-{stamp}.preserved.jsonl"):
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                if link:
                    os.link(path, destination)
                else:
                    os.rename(path, destination)
                return destination
            except FileNotFoundError:
                if not path.exists():
                    raise
                logging.getLogger(__name__).exception("Could not move the live journal to %s", destination.name)
            except OSError:
                logging.getLogger(__name__).exception("Could not move the live journal to %s", destination.name)
        return None

    def _archive_stamp(self, directory: Path) -> int:
        """The number naming the next journal moved aside in ``directory``: after every earlier
        one, whatever the clock does (recovery reads them in this order)."""
        with self._live_lock:
            last = self._archive_stamps.get(str(directory))
        if last is None:
            last = 0
            for path in [*(directory / OUTPUT_DIRECTORY).glob("journal-*.jsonl"),
                         *directory.glob("journal-*.preserved.jsonl")]:
                try:
                    last = max(last, int(path.name.split("-", 1)[1].split(".", 1)[0]))
                except (IndexError, ValueError):
                    pass
        with self._live_lock:
            last = max(last, self._archive_stamps.get(str(directory), 0))
            stamp = self._archive_stamps[str(directory)] = max(time.time_ns(), last + 1)
        return stamp

    @staticmethod
    def _copy_aside(path: Path, destination: Path) -> Path | None:
        """Copy a journal that cannot be renamed beside the outputs, then remove it; where it
        went, or None (the journal stays in place, uncopied)."""
        try:
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError:
            logging.getLogger(__name__).exception("Could not copy the live journal to %s", destination.name)
            return None
        try:
            with open(path, "rb") as source:
                for block in iter(lambda: source.read(1 << 20), b""):
                    view = memoryview(block)
                    while view:
                        view = view[os.write(fd, view):]
            os.fsync(fd)
            os.unlink(path)
            return destination
        except OSError:
            logging.getLogger(__name__).exception("Could not copy the live journal to %s", destination.name)
            destination.unlink(missing_ok=True)
            return None
        finally:
            os.close(fd)

    def _set_aside(self, thread_id: str, journal: _LiveJournal, keep: bool, *, link: bool):
        """Link the live journal beside the outputs when it holds evidence, ``keep``, or is not
        this journal's file. The link made; True when none is needed; None when the journal
        cannot be replaced (it must be kept and could not be linked)."""
        live = self.directory_for(thread_id) / "live.jsonl"
        try:
            identity = _file_identity(os.stat(live))
        except FileNotFoundError:
            return True
        except OSError:
            identity = None
        if journal.identity is not None and identity != journal.identity:
            keep = True  # Another process's journal: its frames stay readable for recovery.
        if not keep:
            holds = journal.evidence
            if holds is None:
                holds = self._file_holds_evidence(live)
            if not holds:
                return True
        try:
            return self._move_aside(live, link=True)
        except FileNotFoundError:
            return True

    # ------------------------------------------------------------------
    # Claude transport journal (transport.jsonl), for the provider projection
    # ------------------------------------------------------------------

    def append_transport(self, thread_id: str, frame: dict) -> None:
        """Append a Claude transport frame applied since the projection last saved its adapter.

        Written by the projection's one applying thread.
        """
        if not thread_id:
            return
        line = _encode_line({**frame, "observed_at": frame.get("observed_at", round(time.time(), 3))})
        with self._transport_lock:
            self._append_transport_line(thread_id, line)

    def _append_transport_line(self, thread_id: str, line: bytes) -> None:
        """Append one encoded line to the transport journal; under _transport_lock."""
        with self._live_lock:
            fd = self._transport_fds.get(thread_id)
        if fd is None:
            directory = self.directory_for(thread_id)
            directory.mkdir(parents=True, exist_ok=True)
            fd = os.open(directory / "transport.jsonl", os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                _end_with_complete_line(fd)  # An earlier process may have stopped inside a line.
            except OSError:
                os.close(fd)
                raise
            with self._live_lock:
                self._transport_fds[thread_id] = fd
        if thread_id in self._transport_torn:
            _end_with_complete_line(fd)
            self._transport_torn.discard(thread_id)
        view = memoryview(line)
        try:
            while view:
                view = view[os.write(fd, view):]
        except OSError:
            self._transport_torn.add(thread_id)
            raise
        self._transport_torn.discard(thread_id)

    def truncate_transport(self) -> None:
        """Empty the transport journals once the projection saved adapter state reflecting them."""
        with self._live_lock:
            descriptors = list(self._transport_fds.items())
            self._transport_fds.clear()
        for thread_id, fd in descriptors:
            try:
                os.ftruncate(fd, 0)
                self._transport_torn.discard(thread_id)
            except OSError:
                logging.getLogger(__name__).exception("Could not empty the transport journal of %s", thread_id)
            finally:
                os.close(fd)

    def _transport_frames(self, thread_id: str):
        """Frames to replay into a restored Claude adapter, from the transport journal."""
        directory = self.directory_for(thread_id)
        self._adopt_earlier_transport(thread_id, directory)
        try:
            journal = open(directory / "transport.jsonl", "rb")
        except FileNotFoundError:
            return
        with journal:
            yield from _journal_frames(journal, evidence=False)

    def _adopt_earlier_transport(self, thread_id: str, directory: Path) -> None:
        """Copy the transport frames an earlier version's runtime wrote to the live journal
        into the transport journal, so restores still replay them after it is retired.

        Without a transport journal, one is created holding them. Otherwise only frames
        after its last sequence are appended: an earlier runtime (after a rollback) applied
        them since. Replay skips frames the saved adapter state already reflects.
        """
        transport = directory / "transport.jsonl"
        latest = None
        exists = transport.exists()
        if exists:
            with open(transport, "rb") as existing:
                for frame in _journal_frames(existing, evidence=False):
                    if isinstance(frame.get("sequence"), int):
                        latest = frame["sequence"] if latest is None else max(latest, frame["sequence"])
        try:
            live = open(directory / "live.jsonl", "rb")
        except FileNotFoundError:
            return
        with live:
            frames = (frame for frame in _journal_frames(live, evidence=False)
                      if "stream" in frame and "data" in frame
                      and (latest is None or (isinstance(frame.get("sequence"), int) and frame["sequence"] > latest)))
            if exists:
                with self._transport_lock:
                    for frame in frames:
                        self._append_transport_line(thread_id, _encode_line(frame))
                return
            staged = directory / f"transport.jsonl.{os.getpid()}.{uuid.uuid4().hex}.new"
            fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600)
            adopted = False
            try:
                for frame in frames:
                    adopted = True
                    line = memoryview(_encode_line(frame))
                    while line:
                        line = line[os.write(fd, line):]
                os.fsync(fd)
            except BaseException:
                os.close(fd)
                staged.unlink(missing_ok=True)
                raise
            os.close(fd)
        try:
            if adopted:
                os.link(staged, transport)  # Never replaces a transport journal written meanwhile.
        except FileExistsError:
            pass
        finally:
            staged.unlink(missing_ok=True)

    def replay_transport_turn(self, thread_id: str, base_turn: dict | None = None, *,
                              stream_state: dict | None = None, stream_seed: dict | None = None,
                              after_sequence: int | None = None,
                              through_sequence: int | None = None) -> dict | None:
        """Bring a restored Claude adapter turn up to date from the transport journal.

        ``after_sequence`` and ``through_sequence`` bound the transport frames replayed:
        frames the saved adapter state reflects and frames the transport delivers again are
        skipped. ``stream_seed`` is the saved stream position replay continues, and
        ``stream_state`` receives the position after it.
        """
        low = after_sequence if isinstance(after_sequence, int) else float("-inf")
        high = through_sequence if isinstance(through_sequence, int) else float("inf")
        frames = (frame for frame in self._transport_frames(thread_id)
                  if not isinstance(frame.get("sequence"), int) or low < frame["sequence"] <= high)
        return self._replay_single_turn(thread_id, frames, base_turn, stream_state=stream_state,
                                        stream_seed=stream_seed)

    # ------------------------------------------------------------------
    # Journal readers
    # ------------------------------------------------------------------

    def append_live(self, thread_id: str, event: dict) -> None:
        """Append one provider frame as an earlier version's journal held it (no checkpoint).

        For reading and recovering such journals; this version journals through journal_live.
        """
        directory = self.directory_for(thread_id)
        directory.mkdir(parents=True, exist_ok=True)
        line = _encode_line({**event, "observed_at": event.get("observed_at", round(time.time(), 3))})
        with self._live_append_lock(thread_id):
            fd = os.open(directory / "live.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
            with self._live_lock:
                journal = self._journals.get(thread_id)
                if journal is not None and journal.state != "current":
                    journal.state = None  # Examined again when next needed.

    def reconstruct_live_turn(self, thread_id: str, base_turn: dict | None = None, *,
                              stream_state: dict | None = None, stream_seed: dict | None = None) -> dict | None:
        """Apply an earlier version's journal of one turn's frames to ``base_turn``."""
        journal = self._open_live(thread_id)
        if journal is None:
            return base_turn
        with journal:
            turn = self._replay_single_turn(thread_id, _journal_frames(journal, evidence=False), base_turn,
                                            stream_state=stream_state, stream_seed=stream_seed)
            coverage = self._consumed_prefix(journal)
            if turn is not None and coverage:
                turn = SavedHistory(turn)
                turn.legacy_coverage = coverage
            return turn

    def read_live_events(self, thread_id: str) -> list[dict]:
        """Every frame of the live journal (tests and diagnostics)."""
        journal = self._open_live(thread_id)
        if journal is None:
            return []
        with journal:
            return list(_journal_frames(journal, evidence=False))

    def _journal_turns(self, thread_id: str, journal) -> list[dict] | None:
        """The turns an open journal holds, as last applied; None for an earlier version's journal.

        Each turn is rebuilt from its latest checkpoint and the frames after it, never
        merged with a saved copy.
        """
        journal.seek(0)
        if journal.read(len(JOURNAL_CHECKPOINT_PREFIX)) != JOURNAL_CHECKPOINT_PREFIX:
            return None
        journal.seek(0)
        replays: dict[str, _TurnReplay] = {}
        # A native Muse item/delta names only its item: the turn whose item it extends.
        native_owners: dict[str, str] = {}
        for entry in _journal_frames(journal, evidence=False):
            if entry.get("journalCheckpoint"):
                for turn in entry.get("turns") or []:
                    if isinstance(turn, dict) and turn.get("id"):
                        replays[str(turn["id"])] = _TurnReplay(turn)
                continue
            turn_id = _frame_turn_id(entry)
            params = entry.get("params") if isinstance(entry.get("params"), dict) else {}
            if turn_id is not None and is_native_item(params.get("item")):
                native_owners[params["item"]["itemId"]] = turn_id
            elif turn_id is None and entry.get("method") == "item/delta":
                turn_id = native_owners.get(params.get("itemId"))
            if turn_id is None:
                continue
            replay = replays.get(turn_id)
            if replay is None:  # Never written: a journal holds each turn from a checkpoint.
                replay = replays[turn_id] = _TurnReplay({"id": turn_id, "status": "inProgress", "items": []})
            replay.apply(entry, entry)
        return [replay.finish() for replay in replays.values()]

    def _replay_single_turn(self, thread_id: str, events, base_turn: dict | None, *,
                            stream_state: dict | None = None, stream_seed: dict | None = None) -> dict | None:
        """Apply provider frames to one turn, as an earlier version's journal and the
        transport journal hold them (frames of one turn, from a base turn saved elsewhere)."""
        first = next(events, None)
        if first is None:
            return base_turn
        replay = _TurnReplay(copy.deepcopy(base_turn) if isinstance(base_turn, dict) else
                             {"id": None, "status": "inProgress", "items": []})
        replay.claude.seed(stream_seed)
        for entry in _chain_first(first, events):
            payload = entry
            if "stream" in entry and "data" in entry:
                if entry.get("stream") != "stdout":
                    continue
                try:
                    payload = json.loads(entry["data"]) if isinstance(entry["data"], str) else entry["data"]
                except ValueError:
                    continue
            if isinstance(payload, dict):
                replay.apply(payload, entry, single=True)
        turn = replay.finish()
        claude = replay.claude
        if stream_state is not None and claude.ordinal:
            stream_state.update(claude.stream_state())
        if not turn.get("id"):
            # Providers also journal configuration and usage before the first prompt.
            if not replay.activity and base_turn is None:
                return None
            # Provider work that no Ribbon Field turn recorded, such as an
            # earlier backend dropping a Claude background-task wake. A stable
            # identity lets a later save persist it exactly once.
            turn["id"] = ("recovered-" + claude.first_message_id) if claude.first_message_id else "recovered-live-turn"
            turn["recoveredFromLiveJournal"] = True
            claude.apply_times(self._live_message_times(thread_id, claude))
            if claude.started_at is not None and turn.get("startedAt") is None:
                turn["startedAt"] = claude.started_at
            if claude.finished():
                # The journal ends with a final response and every tool result.
                turn["status"] = "completed"
                turn["completedAt"] = claude.last_observed_at or self._live_modified_at(thread_id)
        return turn

    def _live_message_times(self, thread_id: str, replay: "_ClaudeJournalReplay") -> dict:
        resolver = self.live_message_times
        if resolver is None or not replay.untimed_message_ids():
            return {}
        try:
            return resolver(thread_id) or {}
        except Exception:  # noqa: BLE001 -- timing recovery must never fail a read.
            return {}

    def _live_modified_at(self, thread_id: str) -> float | None:
        try:
            return (self.directory_for(thread_id) / "live.jsonl").stat().st_mtime
        except OSError:
            return None

    # ------------------------------------------------------------------
    # Metadata file helpers (meta.json)
    # ------------------------------------------------------------------

    def _read_meta(self, thread_id: str, *, generation=None):
        if generation is None:
            with generations.reading_directory(self.directory_for(thread_id)) as present:
                if not present:
                    return None
                with self.store.reading(), self.store._connection() as db:
                    generation = transcript_head(db, thread_id)[1]
                return self._read_meta(thread_id, generation=generation)
        cached = self._meta_cache.get(thread_id)
        if generation and cached and cached[0] == generation:
            return dict(cached[1])
        meta = read_metadata(self.directory_for(thread_id), generation)
        if generation:
            self._meta_cache[thread_id] = (generation, meta)
        return meta

    def _record_coverage(self, thread_id: str, meta: dict | None) -> None:
        partial = isinstance(meta, dict) and (
            ("__raw_history__" in meta and not isinstance(meta["__raw_history__"], dict))
            or bool(meta.get("historyUnavailable"))
        )
        with self._coverage_lock:
            self._update_coverage(thread_id, partial)

    def _update_coverage(self, thread_id, partial):
        if self._coverage_changes is not None:
            self._coverage_changes[thread_id] = partial
        if self._saved_threads is not None:
            self._saved_threads.discard(thread_id)
            self._partial_threads.discard(thread_id)
            if partial is not None:
                (self._partial_threads if partial else self._saved_threads).add(thread_id)

    def coverage_sets(self, db: sqlite3.Connection, tables: set[str], search: Any, *,
                      stopped=lambda: False) -> tuple[set[str], set[str]]:
        """Share a single initial scan without ever blocking transcript commits."""
        with self._coverage_build_lock:
            with self._coverage_lock:
                if self._saved_threads is not None:
                    return set(self._saved_threads), set(self._partial_threads)
                self._coverage_changes = {}
            try:
                saved, partial = self._scan_coverage(db, tables, search, stopped)
                with self._coverage_lock:
                    if stopped():
                        return set(), set()
                    self._saved_threads, self._partial_threads = saved, partial
                    changes, self._coverage_changes = self._coverage_changes, None
                    for tid, state in changes.items():
                        self._update_coverage(tid, state)
                    return set(saved), set(partial)
            finally:
                with self._coverage_lock:
                    self._coverage_changes = None

    def _scan_coverage(self, db, tables, search, stopped):
        indexed_ids = search.indexed_thread_ids()
        all_saved: set[str] = set()
        all_partial: set[str] = set()

        if "thread_turns" in tables:
            source = "SELECT DISTINCT thread_id FROM thread_turns"
            if "transcript_heads" in tables:
                source += " UNION SELECT thread_id FROM transcript_heads"
            rows = db.execute(source).fetchall()
            missing_transcript_threads = []
            for row in rows:
                if stopped():
                    return set(), set()
                tid = row[0]
                meta = self._read_meta(tid) or {}
                if meta.get("historyUnavailable"):
                    all_partial.add(tid)
                else:
                    all_saved.add(tid)
                if tid not in indexed_ids:
                    missing_transcript_threads.append(tid)
            for tid in missing_transcript_threads:
                if stopped():
                    return set(), set()
                history = self.read_full_history(tid)
                if isinstance(history, dict):
                    pairs = [
                        (seq, turn)
                        for seq, turn in enumerate(history.get("turns") or [])
                        if isinstance(turn, dict) and turn.get("status") != "inProgress"
                    ]
                    if pairs:
                        search.index_turns_sync(tid, pairs, only_missing=True)

        if self.root.exists():
            try:
                for shard in os.scandir(self.root):
                    if stopped():
                        return set(), set()
                    if not shard.is_dir():
                        continue
                    for entry in os.scandir(shard.path):
                        if not entry.is_dir():
                            continue
                        meta_file = Path(entry.path) / "meta.json"
                        if not meta_file.exists():
                            continue
                        try:
                            parsed = json.loads(meta_file.read_bytes().decode("utf-8"))
                        except (OSError, ValueError, UnicodeError):
                            continue
                        if isinstance(parsed, dict) and "__raw_history__" in parsed:
                            continue
                        tid = parsed.get("id") if isinstance(parsed, dict) else None
                        if isinstance(tid, str) and tid not in all_saved and tid not in all_partial:
                            if parsed.get("historyUnavailable"):
                                all_partial.add(tid)
                            else:
                                all_saved.add(tid)
            except OSError:
                pass

        return all_saved, all_partial

    def _load_index_cache(self, thread_id: str, revision: int) -> list[tuple]:
        cached = self._index_cache.get(thread_id)
        if cached is not None and cached[0] == revision:
            return list(cached[1])
        with self.store.reading(), self.store._connection() as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_turns'"
            ).fetchone()
            if not exists:
                return []
            rows = db.execute(
                """SELECT turn_seq, turn_id, status, compact_offset, compact_length,
                          full_offset, full_length, file_generation
                   FROM thread_turns WHERE thread_id = ? ORDER BY turn_seq ASC""",
                (thread_id,),
            ).fetchall()
        return [self._index_entry(row, None) for row in rows]

    @staticmethod
    def _index_entry(row, stamp):
        return (row["turn_id"], row["status"], row["compact_offset"], row["compact_length"],
                row["full_offset"], row["full_length"], row["file_generation"], stamp)

    def _admit_storage_format(self):
        if self._format_admitted:
            return
        from .desktop_runtime import SCHEMA_VERSION, atomic_json, read_json, runtime_directory
        marker = runtime_directory(self.database_path) / "schema.json"
        if marker.exists():
            record = read_json(marker)
            if record["schema"] < SCHEMA_VERSION:
                atomic_json(marker, {**record, "schema": SCHEMA_VERSION})
        self._format_admitted = True

    def prepare_turns_write(self, thread_id: str, history: Any, *,
                            journal_wait: float | None = LIVE_FLUSH_WAIT_SECONDS) -> dict[str, Any]:
        """Write new/updated JSONL turn records on disk outside any SQLite transaction.

        Returns a commit plan consumed by ``commit_turns_index(db, plan)``. A snapshot
        naming its live journal mark (``LIVE_MARK_FIELD``) is written only once the
        journal holds every frame it reflects, so committed rows are never ahead of the
        journal; JournalBusy is raised when that takes longer than ``journal_wait``.
        """
        mark = history.pop(LIVE_MARK_FIELD, None) if isinstance(history, dict) else None
        if isinstance(mark, int) and not self.flush_live(thread_id, mark, wait=journal_wait):
            raise JournalBusy()
        self._admit_storage_format()
        directory = self.directory_for(thread_id)
        generations.ensure_directory(directory)
        lease = generations.DirectoryLease(directory)
        try:
            generations.ensure_identity(directory, thread_id)
            plan = self._prepare_turns_write(thread_id, history)
        except BaseException:
            lease.close()
            raise
        plan["lease"] = lease
        plan["live_mark"] = mark
        return plan

    def _prepare_turns_write(self, thread_id: str, history: Any) -> dict[str, Any]:
        directory = self.directory_for(thread_id)
        with self.store.reading(), self.store._connection() as db:
            revision, old_meta, coverage = transcript_head(db, thread_id)
        turns = history.get("turns") if isinstance(history, dict) else None
        raw = not isinstance(history, dict) or (turns is not None and (
            not isinstance(turns, list) or any(not isinstance(turn, dict) or
                (turn.get("items") is not None and not isinstance(turn["items"], list)) for turn in turns)))
        meta = {"__raw_history__": history} if raw else {k: v for k, v in history.items() if k != "turns"}
        meta_changed = meta != self._read_meta(thread_id, generation=old_meta)
        metadata = old_meta
        if meta_changed:
            metadata = generations.write_snapshot(directory, _encode_line(meta), metadata=True)
            generations.sync_directory(directory)
        journal_coverage = getattr(history, "legacy_coverage", None)
        if not journal_coverage and isinstance(turns, list):
            journal_coverage = next((turn.legacy_coverage for turn in reversed(turns)
                                     if isinstance(turn, SavedHistory) and turn.legacy_coverage), None)
        journal_coverage = journal_coverage or coverage
        meta_changed |= journal_coverage != coverage
        header = {"base_revision": revision, "metadata_generation": metadata, "meta": meta,
                  "old_metadata": old_meta if meta_changed else 0, "legacy_journal": journal_coverage}
        if raw:
            return {**header, "thread_id": thread_id, "raw_only": True, "upserts": [], "truncate_from": 0,
                    "changed": True}
        turns = turns or []
        existing = self._load_index_cache(thread_id, revision)
        existing_count = len(existing)

        changed_sequences = []
        new_entries = list(existing[:len(turns)])
        for seq, turn in enumerate(turns):
            if seq >= existing_count:
                new_entries.append(None)
            else:
                entry = existing[seq]
                if str(turn.get("id") or f"turn-{seq}") == entry[0]:
                    stamp = _quick_turn_stamp(turn)
                    if entry[7] is not None and stamp == entry[7]:
                        continue
                    if entry[7] is None:
                        candidate = _encode_line(turn)
                        if len(candidate) == entry[5]:
                            path = generations.record_path(directory, "full", entry[6])
                            with transcript_compression.open_reader(path) as source:
                                if _pread_exact(source, entry[5], entry[4]) == candidate:
                                    new_entries[seq] = (*entry[:7], stamp)
                                    continue
            changed_sequences.append(seq)

        if not changed_sequences and len(turns) == existing_count:
            return {
                **header, "previous_length": existing_count,
                "thread_id": thread_id, "raw_only": False, "upserts": [], "truncate_from": len(turns),
                "changed": meta_changed, "new_cache": new_entries, "finalized_turns": [],
                "all_finalized": all(t.get("status") != "inProgress" for t in turns),
            }

        upserts = []
        finalized_turns = []
        retained_turns = {seq: self._retained(thread_id, turns[seq], reading=False)
                          for seq in changed_sequences}
        journal_outputs_stored = self._store_journal_outputs(thread_id, retained_turns)
        # Only final revisions share an append log. Its flock serializes both
        # cursors; the directory lease protects the pair until index commit.
        with contextlib.ExitStack() as files:
            full = compact = None
            for seq, retained in retained_turns.items():
                turn = turns[seq]
                turn_id = str(turn.get("id") or f"turn-{seq}")
                status = str(turn.get("status") or "completed")
                full_line = _encode_line(retained)
                full_length = len(full_line)
                if status == "inProgress":
                    generation = generations.write_snapshot(directory, full_line)
                    full_offset = compact_offset = 0
                    compact_length = full_length
                else:
                    generation = 0
                    if full is None:
                        # A compressed file is restored before records are appended to it.
                        for name in ("turns.full.jsonl", "turns.compact.jsonl"):
                            transcript_compression.ensure_plain(directory / name)
                        full = files.enter_context(open(directory / "turns.full.jsonl", "ab",
                                                        opener=generations.private_file))
                        fcntl.flock(full.fileno(), fcntl.LOCK_EX)
                        full.seek(0, os.SEEK_END)
                        compact = files.enter_context(open(directory / "turns.compact.jsonl", "ab",
                                                           opener=generations.private_file))
                    full_offset = full.tell()
                    compact_offset = compact.tell()
                    compact_line = _encode_line(abridge_turn(retained, full_offset=full_offset,
                                                              full_length=full_length))
                    full.write(full_line)
                    compact.write(compact_line)
                    compact_length = len(compact_line)
                    finalized_turns.append((seq, retained))
                location = (compact_offset, compact_length, full_offset, full_length, generation)
                upserts.append((thread_id, seq, turn_id, status, seconds(turn.get("startedAt")),
                                seconds(turn.get("completedAt")), *location))
                new_entries[seq] = (turn_id, status, *location, _quick_turn_stamp(turn))
            if full is not None:
                for stream in (full, compact):
                    stream.flush()
                    os.fsync(stream.fileno())
        if upserts:
            generations.sync_directory(directory)
        return {
            **header, "previous_length": existing_count,
            "thread_id": thread_id,
            "raw_only": False,
            "upserts": upserts,
            "truncate_from": len(turns),
            "changed": True,
            "new_cache": new_entries,
            "replaced_slots": {existing[seq][6] for seq in (*changed_sequences, *range(len(turns), existing_count))
                               if seq < existing_count and existing[seq][6] < 0},
            "finalized_turns": finalized_turns,
            "all_finalized": all(t.get("status") != "inProgress" for t in turns),
            # An output the journal holds but could not be written keeps the journal as evidence.
            "keep_live": not journal_outputs_stored,
        }

    def commit_turns_index(self, db: sqlite3.Connection, plan: dict[str, Any]) -> bool:
        """Apply prepared thread_turns index updates inside an open SQLite write scope."""
        if not self._schema_ready:
            ensure_schema(db)
            self._schema_ready = True
        thread_id = plan["thread_id"]
        try:
            return self._apply_turns_index_rows(db, thread_id, plan)
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            ensure_schema(db)
            self._schema_ready = True
            return self._apply_turns_index_rows(db, thread_id, plan)

    def _apply_turns_index_rows(self, db: sqlite3.Connection, thread_id: str, plan: dict[str, Any]) -> bool:
        if not db.in_transaction:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
        base = plan["base_revision"]
        if transcript_head(db, thread_id)[0] != base:
            raise JournalBusy("History changed after this snapshot was prepared. Retry the save.")
        if plan["changed"]:
            db.execute("INSERT OR REPLACE INTO transcript_heads VALUES (?, ?, ?, ?)",
                       (thread_id, base + 1, plan["metadata_generation"], plan["legacy_journal"]))
        if plan["raw_only"]:
            db.execute("DELETE FROM thread_turns WHERE thread_id = ?", (thread_id,))
            return True

        prev_len = plan["previous_length"]
        truncate_from = plan["truncate_from"]
        if truncate_from < prev_len:
            db.execute("DELETE FROM thread_turns WHERE thread_id = ? AND turn_seq >= ?", (thread_id, truncate_from))
        upserts = plan["upserts"]
        if upserts:
            db.executemany(
                """INSERT OR REPLACE INTO thread_turns (
                       thread_id, turn_seq, turn_id, status, started_at, completed_at,
                       compact_offset, compact_length, full_offset, full_length, file_generation
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                upserts,
            )
        return bool(plan["changed"])

    def finalize_turns_commit(self, plan: dict[str, Any]) -> None:
        """Update in-memory caches after SQLite commits, and settle the live journal."""
        thread_id = plan["thread_id"]
        self.write_generation += 1
        if plan["raw_only"]:
            self._index_cache.pop(thread_id, None)
        else:
            self._index_cache[thread_id] = (plan["base_revision"] + int(plan["changed"]), plan["new_cache"])
            self._record_coverage(thread_id, plan["meta"])
        plan["lease"].close()
        self._live_saved(plan)
        retired = [(generations.record_path(self.directory_for(thread_id), "full", g), g)
                   for g in plan.get("replaced_slots", ())]
        if plan.get("old_metadata"):
            g = plan["old_metadata"]
            retired.append((generations.metadata_path(self.directory_for(thread_id), g), g))
        if retired or thread_id in self._collection_deferred:
            candidates = None if thread_id in self._collection_deferred else retired
            try:
                self._collect_generations(thread_id, retired=candidates)
            except (OSError, sqlite3.Error):
                self._collection_deferred.add(thread_id)
                logging.getLogger(__name__).warning("Transcript reclamation deferred for %s", thread_id, exc_info=True)

    @staticmethod
    def _prefix_digest(stream, length):
        stream.seek(0)
        digest = hashlib.sha256()
        while length:
            block = stream.read(min(1 << 20, length))
            if not block:
                raise JournalBusy("The journal changed while recording its consumed prefix.")
            digest.update(block)
            length -= len(block)
        return digest.hexdigest()

    def _consumed_prefix(self, live):
        end = live.tell()
        live.seek(0)
        if not end or live.read(len(JOURNAL_CHECKPOINT_PREFIX)) == JOURNAL_CHECKPOINT_PREFIX:
            return None
        st = os.fstat(live.fileno())
        return json.dumps([st.st_dev, st.st_ino, end, self._prefix_digest(live, end)])

    def _unconsumed_offset(self, journal, coverage):
        if coverage:
            dev, ino, size, digest = json.loads(coverage)
            st = os.fstat(journal.fileno())
            if ((dev, ino) == (st.st_dev, st.st_ino) and size <= st.st_size
                    and self._prefix_digest(journal, size) == digest):
                return size
        return 0

    def _live_saved(self, plan: dict[str, Any]) -> None:
        """Settle the live journal once committed rows reflect the plan's snapshot.

        A live session settles a snapshot it marked (see settle_live). A history saved
        without a session reflects an earlier version's journal it was read with, which
        is then retired; this version's journals are settled only by their session.
        """
        thread_id = plan["thread_id"]
        mark, saved = plan.get("live_mark"), getattr(self, "live_saved", None)
        if isinstance(mark, int) and saved is not None:
            saved(thread_id, mark, keep=bool(plan.get("keep_live")))
        elif mark is None and (plan.get("upserts") or plan.get("all_finalized") or plan.get("raw_only")):
            self.examine_live(thread_id)
            legacy = plan.get("legacy_journal")
            if legacy:
                try:
                    st = (self.directory_for(thread_id) / "live.jsonl").stat()
                except FileNotFoundError:
                    return
                if list((st.st_dev, st.st_ino, st.st_size)) != json.loads(legacy)[:3]:
                    return  # A later legacy frame is still needed.
            with self._live_lock:
                journal = self._journal(thread_id)
                if journal.state != "earlier" or not legacy:
                    return
                journal.queued += 1
                # Kept: its frames may hold the only copy of an output.
                journal.queue.append((journal.queued, "retire", b"", (), True))
                journal.state = "absent"
            self.drain_live(thread_id)

    def save_turns(self, thread_id: str, history: Any, *, on_commit_db=None) -> dict[str, Any]:
        """Incrementally append new/updated turns to JSONL and upsert thread_turns."""
        with self._thread_lock(thread_id):
            plan = self.prepare_turns_write(thread_id, history)
            if plan["changed"] or on_commit_db is not None or plan.get("live_mark") is not None:
                with self.store.database_operation("transcript.save", priority="background"), self.store._connection() as db:
                    changed = self.commit_turns_index(db, plan)
                    if on_commit_db is not None:
                        on_commit_db(db, changed)
                self.finalize_turns_commit(plan)
            else:
                changed = bool(plan["changed"])
                plan["lease"].close()
                self._live_saved(plan)  # The committed rows already reflect the snapshot.

        if plan.get("finalized_turns"):
            search = getattr(self.store, "search_store", None)
            if search is not None:
                search.enqueue_turns(thread_id, plan["finalized_turns"])
        written_bytes = sum(row[7] + row[9] for row in plan.get("upserts", ()))
        return {
            "changed": changed,
            "written_turns": len(plan.get("upserts", ())),
            "written_bytes": written_bytes,
        }

    # ------------------------------------------------------------------
    # Indexed reads: pin generations before selecting their ranges.
    # ------------------------------------------------------------------

    def has_thread(self, thread_id: str, *, db: sqlite3.Connection | None = None) -> bool:
        if self._read_meta(thread_id) is not None:
            return True
        if db is not None:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_turns'"
            ).fetchone()
            return bool(
                exists
                and db.execute("SELECT 1 FROM thread_turns WHERE thread_id = ? LIMIT 1", (thread_id,)).fetchone()
            )
        with self.store.reading(), self.store._connection() as conn:
            return self.has_thread(thread_id, db=conn)

    def read_window(
        self,
        thread_id: str,
        *,
        before_seq: int | None = None,
        limit: int = RECENT_TURNS,
        live_turn: dict | None = None,
        active_turn_id: str | None = None,
    ) -> dict | None:
        """Read each generation using coalesced pread ranges."""
        with generations.reading_directory(self.directory_for(thread_id)) as present:
            if not present:
                if live_turn is None:
                    return None
                return {"id": thread_id, "turns": [copy.deepcopy(live_turn)] if before_seq is None else [],
                        "earlierTurns": 0, "view": "recent"}
            if before_seq is not None or live_turn is not None:
                return self._read_window(thread_id, None, before_seq=before_seq, limit=limit,
                                         live_turn=live_turn, active_turn_id=active_turn_id)
            return self._with_live(thread_id, lambda live: self._read_window(
                thread_id, live, before_seq=before_seq, limit=limit, live_turn=live_turn,
                active_turn_id=active_turn_id))

    def _with_live(self, thread_id: str, read):
        """Read rows and the live journal consistently.

        The journal is opened before the rows are read and read to its end after them.
        A journal is replaced or removed only after committed rows reflect it, and a save
        commits only once the journal holds what it reflects; so when the same journal file
        is current before and after the read, the journal holds at least what the rows
        reflect. Otherwise the read is repeated; the last attempt holds the conversation's
        append lock, under which this process neither replaces nor removes its journal. It
        waits for that lock a bounded time (a stalled journal write holds it), then fails as
        busy and is retried.
        """
        path = self.directory_for(thread_id) / "live.jsonl"
        for attempt in range(LIVE_READ_ATTEMPTS):
            if attempt == LIVE_READ_ATTEMPTS - 1:
                append_lock = self._live_append_lock(thread_id)
                if not append_lock.acquire(timeout=LIVE_FLUSH_WAIT_SECONDS):
                    break
            try:
                try:
                    result, opened, current = self._read_live_once(thread_id, read, path)
                except _JournalsChanged:
                    continue  # Unknown: read again.
                if current == opened:
                    return result
            finally:
                if attempt == LIVE_READ_ATTEMPTS - 1:
                    append_lock.release()
        # Replaced during every attempt, by another process: the read fails and is retried.
        raise JournalBusy("The live journal is busy: it changed during every read, which is retried.")

    def _read_live_once(self, thread_id: str, read, path: Path):
        """``read`` of the open live journal, that journal's file identity, and the identity of
        the file ``path`` names after the read (None when none; _JournalsChanged when unknown).

        The path is examined while the journal read is still open: once closed and replaced,
        its inode number can be reused by the replacement (as on Linux), which would then
        appear to be the file read."""
        live = self._open_live(thread_id)
        try:
            opened = _file_identity(os.fstat(live.fileno())) if live is not None else None
            result = read(live)
            try:
                current = _file_identity(os.stat(path))
            except FileNotFoundError:
                current = None
            except OSError:
                raise _JournalsChanged() from None
            return result, opened, current
        finally:
            if live is not None:
                live.close()

    def _open_live(self, thread_id: str):
        """The open live journal, or None when there is none.

        Any other failure fails the read: a history read without its journal would omit
        frames, and saving it would make the omission permanent.
        """
        try:
            return open(self.directory_for(thread_id) / "live.jsonl", "rb")
        except FileNotFoundError:
            return None

    @staticmethod
    def _holds_frames(live) -> bool:
        """Whether an open journal holds anything; a failure fails the read (see _open_live)."""
        return live is not None and os.fstat(live.fileno()).st_size > 0

    def _read_window(self, thread_id: str, live, *, before_seq, limit, live_turn, active_turn_id) -> dict | None:
        with self.store.reading(), self.store._connection() as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            _, metadata, journal_coverage = transcript_head(db, thread_id)
            if live is not None:
                live.transcript_coverage = journal_coverage
            if not self._schema_ready:
                has_table = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_turns'"
                ).fetchone()
                if not has_table:
                    rows = []
                    remaining = 0
                else:
                    self._schema_ready = True
            if self._schema_ready:
                try:
                    if before_seq is None:
                        rows = db.execute(
                            """SELECT *
                               FROM thread_turns WHERE thread_id = ?
                               ORDER BY turn_seq DESC LIMIT ?""",
                            (thread_id, limit),
                        ).fetchall()
                    else:
                        rows = db.execute(
                            """SELECT *
                               FROM thread_turns WHERE thread_id = ? AND turn_seq < ?
                               ORDER BY turn_seq DESC LIMIT ?""",
                            (thread_id, before_seq, limit),
                        ).fetchall()
                    remaining = (
                        db.execute(
                            "SELECT COUNT(*) FROM thread_turns WHERE thread_id = ? AND turn_seq < ?",
                            (thread_id, rows[-1]["turn_seq"]),
                        ).fetchone()[0]
                        if rows and rows[-1]["turn_seq"] > 0
                        else 0
                    )
                except sqlite3.OperationalError as exc:
                    if "no such table" not in str(exc):
                        raise
                    self._schema_ready = False
                    rows = []
                    remaining = 0

        meta = self._read_meta(thread_id, generation=metadata)
        if meta is not None and "__raw_history__" in meta:
            raw_val = copy.deepcopy(meta["__raw_history__"])
            return raw_val if isinstance(raw_val, dict) else None
        live_recovered = None
        if before_seq is None and live_turn is None:
            live_recovered = self._holds_frames(live)
        if not rows and meta is None and live_turn is None and not live_recovered:
            return None

        ordered = list(reversed(rows))
        turns: list[dict] = []
        if ordered:
            directory = self.directory_for(thread_id)
            for row, raw_line in zip(ordered, read_generation_rows(directory, ordered, "compact")):
                if active_turn_id and row["turn_id"] == active_turn_id and live_turn is None:
                    full_turn = self._pread_full_row(directory, row)
                    if full_turn is not None:
                        turns.append(self._retained(thread_id, full_turn))
                        continue
                compact = json.loads(raw_line.decode("utf-8", "surrogatepass"))
                # In-progress rows are saved unabridged; older ones can carry raw outputs.
                turns.append(self._retained(thread_id, compact) if row["status"] == "inProgress" else compact)

        if before_seq is None and live_turn is not None:
            live_copy = copy.deepcopy(live_turn)
            if turns and turns[-1].get("id") == live_copy.get("id"):
                turns[-1] = live_copy
            else:
                turns.append(live_copy)
                if len(turns) > limit:
                    dropped = len(turns) - limit
                    turns = turns[dropped:]
                    remaining += dropped
        elif before_seq is None and live_recovered:
            before_len = len(turns)
            turns = self._merge_live_tail(thread_id, turns, live,
                                          earlier=bool(remaining) and ordered and ordered[0]["turn_seq"])
            if len(turns) > limit:
                dropped = len(turns) - limit
                turns = turns[dropped:]
                remaining += max(0, dropped - (len(turns) - before_len))

        view: dict[str, Any] = dict(meta) if meta is not None else {"id": thread_id}
        view["turns"] = turns
        view["earlierTurns"] = remaining
        if remaining > 0 and ordered:
            view["beforeSeq"] = ordered[0]["turn_seq"]
        elif remaining > 0:
            view["beforeSeq"] = remaining
        view["view"] = "recent"
        return view

    @staticmethod
    def _pread_full_row(directory: Path, row) -> dict:
        raw = next(read_generation_rows(directory, [row], "full"))
        return json.loads(raw.decode("utf-8", "surrogatepass"))

    def read_turn_messages(self, wanted: dict[str, list[int]]) -> dict[str, dict[int, tuple]]:
        """The prose messages of the saved turns at these positions in each conversation.

        One query covers every conversation. An absent turn, or a conversation whose record
        cannot be read, is omitted without affecting the others. Messages are kept in memory
        under the content revision they were read at, so a repeated search opens no files.
        """
        found: dict[str, dict[int, tuple]] = {}
        missing: dict[str, list[int]] = {}
        for row in self._turn_locations(wanted):
            thread_id, seq = row["thread_id"], row["turn_seq"]
            messages = self._turn_messages.get((thread_id, row["revision"], seq))
            if messages is None:
                missing.setdefault(thread_id, []).append(seq)
            else:
                found.setdefault(thread_id, {})[seq] = messages
        if not missing:
            return found
        with contextlib.ExitStack() as leases:
            directories = {}
            for thread_id in missing:
                # Each lease precedes the query below, so collection cannot remove a generation it returns.
                with contextlib.suppress(OSError):
                    directory = self.directory_for(thread_id)
                    if leases.enter_context(generations.reading_directory(directory)):
                        directories[thread_id] = directory
            rows = self._turn_locations({thread_id: missing[thread_id] for thread_id in directories})
            for thread_id, group in itertools.groupby(rows, key=lambda row: row["thread_id"]):
                records = list(group)
                with contextlib.suppress(OSError, ValueError):
                    for row, raw in zip(records, read_generation_rows(directories[thread_id], records, "compact")):
                        turn = json.loads(raw.decode("utf-8", "surrogatepass"))
                        messages = tuple(message[:5] for message in turn_messages(turn, row["turn_seq"]))
                        found.setdefault(thread_id, {})[row["turn_seq"]] = messages
                        self._turn_messages.put((thread_id, row["revision"], row["turn_seq"]), messages)
        return found

    def _turn_locations(self, wanted: dict[str, list[int]]) -> list:
        positions = [[thread_id, seq] for thread_id, seqs in wanted.items() for seq in seqs]
        if not positions:
            return []
        with self.store.reading(), self.store._connection() as db:
            return db.execute(
                """SELECT t.thread_id, t.turn_seq, t.file_generation, t.compact_offset, t.compact_length,
                          COALESCE(h.revision, 0) AS revision
                   FROM json_each(?) AS w CROSS JOIN thread_turns AS t
                   LEFT JOIN transcript_heads AS h ON h.thread_id = t.thread_id
                   WHERE t.thread_id = json_extract(w.value, '$[0]') AND t.turn_seq = json_extract(w.value, '$[1]')
                   ORDER BY t.thread_id, t.turn_seq""", (json.dumps(positions),)).fetchall()

    def read_turn_full(self, thread_id: str, turn_id: str, *, _journal=None) -> dict | None:
        directory = self.directory_for(thread_id)
        with generations.reading_directory(directory) as present:
            if not present:
                return None
            with self.store.reading(), self.store._connection() as db:
                if _journal is not None:
                    if not db.in_transaction:
                        db.execute("BEGIN")
                    _journal.transcript_coverage = transcript_head(db, thread_id)[2]
                row = db.execute(
                    """SELECT * FROM thread_turns
                       WHERE thread_id = ? AND turn_id = ?
                       ORDER BY turn_seq DESC LIMIT 1""", (thread_id, turn_id)).fetchone()
            return self._retained(thread_id, self._pread_full_row(directory, row)) if row else None

    def read_turn_current(self, thread_id: str, turn_id: str) -> dict | None:
        """One turn as last recorded: the live journal's copy when it holds the turn (it reflects
        at least what the row does; see _with_live), otherwise the saved row."""
        def read(live):
            saved = (self.read_turn_full(thread_id, turn_id, _journal=live) if live is not None
                     else self.read_turn_full(thread_id, turn_id))
            if live is None:
                return saved
            turns = self._merge_live_tail(thread_id, [saved] if saved is not None else [], live)
            return next((turn for turn in turns if str(turn.get("id") or "") == turn_id), saved)
        return self._with_live(thread_id, read)

    def read_full_history(self, thread_id: str, *, for_update=False) -> dict | None:
        """Reconstruct complete lossless history from turns.full.jsonl + meta.json."""
        with generations.reading_directory(self.directory_for(thread_id)) as present:
            if not present:
                return None
            return self._with_live(thread_id, lambda live: self._read_full_history(thread_id, live, for_update=for_update))

    def _read_full_history(self, thread_id: str, live, *, for_update=False) -> dict | None:
        with self.store.reading(), self.store._connection() as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            revision, metadata, journal_coverage = transcript_head(db, thread_id)
            if live is not None:
                live.transcript_coverage = journal_coverage
            has_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_turns'"
            ).fetchone()
            rows = (
                db.execute(
                    """SELECT * FROM thread_turns
                       WHERE thread_id = ? ORDER BY turn_seq ASC""",
                    (thread_id,),
                ).fetchall()
                if has_table
                else []
            )
        meta = self._read_meta(thread_id, generation=metadata)
        if meta is not None and "__raw_history__" in meta:
            return copy.deepcopy(meta["__raw_history__"])
        has_live = self._holds_frames(live)
        if not rows and meta is None and not has_live:
            return None

        turns: list[dict] = []
        if rows:
            # A cold resume will save again shortly. Populate the existing
            # revision-checked comparison index from the committed bytes
            # before retention, live replay or any caller can change them.
            entries = []
            for row, raw_line in zip(rows, read_generation_rows(self.directory_for(thread_id), rows, "full"), strict=True):
                turn = json.loads(raw_line.decode("utf-8", "surrogatepass"))
                if for_update:
                    entries.append(self._index_entry(row, _quick_turn_stamp(turn)))
                turns.append(self._retained(thread_id, turn))
            if for_update:
                self._index_cache[thread_id] = (revision, entries)

        if has_live:
            turns = self._merge_live_tail(thread_id, turns, live)

        history: dict[str, Any] = copy.deepcopy(meta) if meta is not None else {"id": thread_id}
        history["turns"] = turns
        if has_live:
            coverage = self._consumed_prefix(live)
            if coverage:
                history = SavedHistory(history)
                history.legacy_coverage = coverage
        return history

    def _has_nonempty_live(self, thread_id: str) -> bool:
        try:
            return (self.directory_for(thread_id) / "live.jsonl").stat().st_size > 0
        except OSError:
            return False

    def _merge_live_tail(self, thread_id: str, turns: list[dict], journal, *, earlier=None) -> list[dict]:
        """Rows with the turns an open live journal holds in place of their saved copies.

        A journal turn reflects at least what its row does (see _with_live), so it replaces
        the row whole. ``earlier`` is the first sequence of a window of rows: a journal turn
        saved before it is not shown in the window. An earlier version's journal holds
        frames applied after the rows were saved, replayed onto the last unfinished row.
        """
        journal_turns = self._journal_turns(thread_id, journal)
        if journal_turns is None:
            base = turns[-1] if turns and turns[-1].get("status") == "inProgress" else None
            journal.seek(self._unconsumed_offset(journal, getattr(journal, "transcript_coverage", None)))
            reconstructed = self._replay_single_turn(thread_id, _journal_frames(journal, evidence=False), base)
            if reconstructed is None:
                return turns
            journal_turns = [reconstructed]
            for existing in turns:
                if existing.get("id") == reconstructed.get("id") \
                        and existing.get("status") in {"completed", "failed", "interrupted"}:
                    return turns
        index = {turn.get("id"): position for position, turn in enumerate(turns)}
        missing = [turn for turn in journal_turns if turn.get("id") not in index]
        hidden = self._saved_before(thread_id, [turn.get("id") for turn in missing], earlier) if earlier else set()
        for turn in journal_turns:
            position = index.get(turn.get("id"))
            if position is not None:
                turns[position] = turn
            elif turn.get("id") not in hidden:
                turns.append(turn)
        return turns

    def _saved_before(self, thread_id: str, turn_ids: list, first_seq: int) -> set:
        """Which of ``turn_ids`` are saved at sequences before ``first_seq``."""
        if not turn_ids:
            return set()
        with self.store.reading(), self.store._connection() as db:
            try:
                rows = db.execute(
                    f"""SELECT turn_id FROM thread_turns WHERE thread_id = ? AND turn_seq < ?
                        AND turn_id IN ({','.join('?' * len(turn_ids))})""",
                    (thread_id, first_seq, *map(str, turn_ids))).fetchall()
            except sqlite3.OperationalError:
                return set()
        return {row[0] for row in rows}

    def turn_status(self, thread_id: str, turn_id: str) -> str | None:
        with self.store.reading(), self.store._connection() as db:
            has_table = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='thread_turns'"
            ).fetchone()
            if not has_table:
                return None
            row = db.execute(
                """SELECT status FROM thread_turns
                   WHERE thread_id = ? AND turn_id = ?
                   ORDER BY turn_seq DESC LIMIT 1""",
                (thread_id, turn_id),
            ).fetchone()
            return row[0] if row else None

    def _collect_generations(self, thread_id, *, retired=None):
        """Remove unreachable records after commit. Never wait for a prepared
        plan, an inventory snapshot or a reader which has selected old offsets.
        """
        directory = self.directory_for(thread_id)
        from . import runtime_update
        from .desktop_runtime import runtime_directory
        update = runtime_update.read(runtime_directory(self.database_path))
        if update and update.get("backup") and update["phase"] not in runtime_update.TERMINAL:
            # The rollback index can still reference earlier generations. Retry
            # the whole directory after the update instead of forgetting the
            # retired files until the maintenance sweep next reaches this thread.
            self._collection_deferred.add(thread_id)
            return 0
        if retired is None:
            files = list(generations.generation_files(directory))
        else:
            files = retired
        if not files:
            return 0
        def referenced(db):
            return {g for g in (transcript_head(db, thread_id)[1],) if g} | {r[0] for r in db.execute(
                "SELECT DISTINCT file_generation FROM thread_turns WHERE thread_id=?", (thread_id,))}
        with self.store.reading(), self.store._connection() as db:
            current = referenced(db)
        if all(g in current for _, g in files):
            self._collection_deferred.discard(thread_id)
            return 0
        with contextlib.ExitStack() as locks:
            def acquire():
                try:
                    locks.callback(generations.DirectoryLease(self.root, exclusive=True).close)
                    locks.callback(generations.DirectoryLease(directory, exclusive=True).close)
                    return True
                except BlockingIOError:
                    return False

            # A real FULL-sync WAL commit covers all preceding index commits.
            # Only then can old files disappear, even after a power failure.
            with self.store.database_operation("transcript.collect", priority="background"), self.store._connection() as db:
                db.execute("PRAGMA synchronous=FULL")
                if not acquire():
                    self._collection_deferred.add(thread_id)
                    return 0
                db.execute("BEGIN IMMEDIATE")
                current = referenced(db)
                db.execute("CREATE TABLE IF NOT EXISTS transcript_collection (id INTEGER PRIMARY KEY, epoch INTEGER)")
                db.execute("INSERT INTO transcript_collection VALUES (1,1) ON CONFLICT(id) DO UPDATE SET epoch=epoch+1")
            removed = 0
            for path, generation in files:
                if generation in current:
                    continue
                try:
                    size = path.stat().st_blocks * 512
                    path.unlink()
                except FileNotFoundError:
                    continue
                removed += size
            self._collection_deferred.discard(thread_id)
            return removed

    def compact_thread(self, thread_id, *, min_dead_bytes=4 << 20, dead_fraction=0.5,
                       include_active=False, max_rows=None, max_bytes=None, stats=None):
        """Copy live ranges outside writer admission and conditionally publish
        their new locators. Full offsets remain valid (sparse holes occupy no
        disk blocks), including coordinates already issued to open clients.
        """
        directory = self.directory_for(thread_id)
        if not directory.is_dir():
            return 0
        with generations.reading_directory(directory):
            with self.store.reading(), self.store._connection() as db:
                # A running thread is not copied, but its superseded generations are
                # still collected below: collection takes the directory lease
                # exclusively and defers while any save or reader holds it.
                active = not include_active and db.execute(
                    "SELECT 1 FROM sessions WHERE session_id=? AND turn_active=1", (thread_id,)).fetchone()
                rows = [] if active else db.execute(
                    """SELECT turn_seq, status, file_generation, full_offset, full_length,
                              compact_offset, compact_length FROM thread_turns
                       WHERE thread_id=? ORDER BY file_generation, full_offset""", (thread_id,)).fetchall()
            from itertools import groupby
            updates = []
            copied = 0
            for old, group in groupby(rows, lambda r: r["file_generation"]):
                if old < 0:
                    continue
                members = list(group)
                full_path = generations.record_path(directory, "full", old)
                compact_path = generations.record_path(directory, "compact", old)
                if transcript_compression.is_compressed(full_path) or transcript_compression.is_compressed(compact_path):
                    continue  # Idle and compressed; a write restores the plain file before records change.
                allocated = sum(p.stat().st_blocks * 512 for p in (full_path, compact_path))
                block_size = os.statvfs(directory).f_frsize
                dead = allocated - generations.minimum_allocation(members, block_size)
                if dead < min_dead_bytes or dead <= allocated * dead_fraction:
                    continue
                if (old > 0 and compact_path.stat().st_size == sum(r["compact_length"] for r in members)
                        and not generations.has_releasable_gap(full_path, members, block_size)):
                    continue
                generation = generations.new_generation()
                with contextlib.ExitStack() as files:
                    full_in = files.enter_context(full_path.open("rb"))
                    compact_in = files.enter_context(compact_path.open("rb"))
                    full_out = compact_out = None
                    full_ranges = []
                    for row in members:
                        if updates and ((max_rows and len(updates) >= max_rows) or
                                        (max_bytes and copied + row["full_length"] > max_bytes)):
                            break
                        fo, fl = row["full_offset"], row["full_length"]
                        co, cl = row["compact_offset"], row["compact_length"]
                        full = _pread_exact(full_in.fileno(), fl, fo)
                        compact = _pread_exact(compact_in.fileno(), cl, co)
                        if len(full) != fl or len(compact) != cl:
                            raise ValueError(f"Short indexed transcript record in {thread_id}")
                        turn = json.loads(full.decode("utf-8", "surrogatepass"))
                        if row["status"] == "inProgress":
                            if compact != full:
                                raise ValueError(f"Running transcript representations differ in {thread_id}")
                            target = generations.write_snapshot(directory, full)
                            new_fo = new_co = 0
                        else:
                            target = generation
                            regenerated = abridge_turn(turn, full_offset=fo, full_length=fl)
                            if regenerated != json.loads(compact.decode("utf-8", "surrogatepass")):
                                raise ValueError(f"Compact transcript differs from full turn in {thread_id}")
                            if full_out is None:
                                full_out = files.enter_context(open(generations.record_path(directory, "full", target),
                                                                   "xb", opener=generations.private_file))
                                compact_out = files.enter_context(open(generations.record_path(directory, "compact", target),
                                                                      "xb", opener=generations.private_file))
                            new_fo, new_co = fo, compact_out.tell()
                            full_out.seek(fo)
                            full_out.write(full)
                            full_ranges.append((fo, fl))
                            compact_out.write(compact)
                        updates.append((target, new_fo, new_co, thread_id, row["turn_seq"], old, fo, fl, co, cl))
                        copied += fl + cl
                    if full_out is not None:
                        generations.release_sparse_blocks(full_out, full_ranges, block_size)
                    for output in (full_out, compact_out):
                        if output is not None:
                            output.flush()
                            os.fsync(output.fileno())
                if max_rows or max_bytes:
                    break
            if updates:
                self._admit_storage_format()
                if stats is not None:
                    stats["copied_rows"] = len(updates)
                generations.sync_directory(directory)
                for start in range(0, len(updates), 64):
                    with self.store.database_operation("transcript.compact", priority="background"), self.store._connection() as db:
                        db.executemany("""UPDATE thread_turns SET file_generation=?, full_offset=?, compact_offset=?
                            WHERE thread_id=? AND turn_seq=? AND file_generation=? AND full_offset=? AND full_length=?
                            AND compact_offset=? AND compact_length=?""", updates[start:start + 64])
        return self._collect_generations(thread_id)

    def compress_idle_generations(self, *, now=None, minimum_age=IDLE_COMPRESSION_SECONDS, deadline=None,
                                  apply=True) -> dict:
        """Compress the record files no save touched for ``minimum_age`` seconds (see transcript_compression).

        A thread directory is compressed only while its exclusive lease is free, so no save or
        reader holds it; a busy directory waits for the next run. Writers restore a compressed
        file before appending, so a conversation that becomes active again keeps working.
        ``apply=False`` only measures what a run would consider. ``deadline`` is a
        ``time.monotonic()`` value after which the run stops with ``complete`` false.
        """
        now = time.time() if now is None else now
        cutoff = now - minimum_age
        report = {"complete": True, "directories": 0, "candidate_files": 0, "candidate_bytes": 0, "files": 0,
                  "logical_bytes": 0, "allocated_before": 0, "allocated_after": 0, "reclaimed_bytes": 0,
                  "deferred_directories": 0, "skipped": {}, "failures": []}
        if not self.root.is_dir():
            return report
        from . import runtime_update
        from .desktop_runtime import runtime_directory
        update = runtime_update.read(runtime_directory(self.database_path))
        if update and update.get("backup") and update["phase"] not in runtime_update.TERMINAL:
            # The runtime the update would roll back to cannot read compressed files.
            report.update(complete=False, reason="A runtime update can still be rolled back.")
            return report

        def skip(reason):
            report["skipped"][reason] = report["skipped"].get(reason, 0) + 1

        for directory in sorted(self.root.glob("*/*")):
            if directory.name.startswith("_") or not directory.is_dir():
                continue
            if deadline is not None and time.monotonic() > deadline:
                report["complete"] = False
                break
            candidates = []
            for path in sorted(directory.iterdir()):
                if not _COMPRESSIBLE_RECORD_FILE.fullmatch(path.name):
                    continue
                try:
                    status = path.stat()
                except OSError:
                    continue
                if status.st_mtime >= cutoff or not status.st_size:
                    continue
                if transcript_compression.is_compressed(path):
                    continue
                candidates.append((path, status))
            if not candidates:
                continue
            report["directories"] += 1
            report["candidate_files"] += len(candidates)
            report["candidate_bytes"] += sum(status.st_blocks * 512 for _, status in candidates)
            if not apply:
                continue
            try:
                lease = generations.DirectoryLease(directory, exclusive=True)
            except BlockingIOError:
                report["deferred_directories"] += 1
                continue
            except OSError as error:
                report["failures"].append({"directory": directory.name, "error": str(error)})
                continue
            try:
                for path, status in candidates:
                    if deadline is not None and time.monotonic() > deadline:
                        report["complete"] = False
                        break
                    try:
                        # Leave a file a save touched since it was listed.
                        if path.stat().st_mtime >= cutoff:
                            skip("written again")
                            continue
                        result = transcript_compression.compress_file(path)
                    except transcript_compression.Skipped as reason:
                        skip(str(reason))
                        continue
                    except OSError as error:
                        report["failures"].append({"file": f"{directory.name}/{path.name}", "error": str(error)})
                        continue
                    report["files"] += 1
                    report["logical_bytes"] += result["logical_bytes"]
                    report["allocated_before"] += result["allocated_before"]
                    report["allocated_after"] += result["allocated_after"]
                transcript_compression.remove_abandoned_staging(directory, older_than=now - 3600)
            finally:
                lease.close()
        report["reclaimed_bytes"] = report["allocated_before"] - report["allocated_after"]
        return report

    def maintenance_threads(self):
        """Include crash debris from a first save which never published rows."""
        with self.store.reading(), self.store._connection() as db:
            indexed = {r[0] for r in db.execute("SELECT thread_id FROM thread_turns UNION SELECT thread_id FROM transcript_heads")}
        yield from maintenance_candidates(self.database_path, indexed)

    def maintain_transcripts(self):
        if self._maintenance_cursor is None:
            self._maintenance_cursor = iter(self.maintenance_threads())
        for _ in range(32):
            tid = next(self._maintenance_cursor, None)
            if tid is None:
                self._maintenance_cursor = None
                break
            stats = {}
            removed = self.compact_thread(tid, max_rows=64, max_bytes=16 << 20, stats=stats)
            if removed or stats.get("copied_rows"):
                break

    def forget(self, thread_id: str) -> None:
        self._index_cache.pop(thread_id, None)
        self._meta_cache.pop(thread_id, None)
        with self._coverage_lock:
            self._update_coverage(thread_id, None)
        self.write_generation += 1


_LEGACY_PREFIXES = (
    "conversation_search_",
    "conversation_substring_",
    "conversation_context_",
    "conversation_routing_",
    "search_publication_",
    "snapshot_cache_",
)
_LEGACY_EXACT_OBJECTS = frozenset(
    {
        "browser_history_chunks",
        "browser_history_chunk_digests",
        "browser_history",
        "coordinator_projection_payloads",
        "transcript_migration_verification",
        "transcript_generations",
        "transcript_legacy_revisions",
        "transcript_storage_control",
        "storage_retirement_generation",
        "snapshot_cache_revisions",
        "search_publications",
    }
)


def _should_drop_object(name: str) -> bool:
    if name in _LEGACY_EXACT_OBJECTS:
        return True
    return name.startswith(_LEGACY_PREFIXES)


def needs_migration(database_path: str | Path) -> bool:
    path = Path(database_path).expanduser().resolve()
    if not path.exists():
        return False
    legacy_flat = Path(str(path) + ".transcripts")
    if legacy_flat.exists():
        return True
    from contextlib import closing
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2.0)) as db:
            rows = db.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view', 'trigger')"
            ).fetchall()
            return any(_should_drop_object(row[0]) for row in rows)
    except sqlite3.Error:
        return False


def migrate_database(
    database_path: str | Path,
    *,
    store: Any = None,
    compact: bool = True,
) -> dict[str, Any]:
    """Idempotently migrate legacy SQLite transcripts/search into Stage 3 JSONL + search.sqlite3."""
    from contextlib import closing
    import shutil
    from .history_persistence import decode_history
    from .search_store import SEARCH_SCHEMA, SearchStore, search_database_path

    path = Path(database_path).expanduser().resolve()
    if not path.exists():
        return {"migrated": False, "threads_migrated": 0, "turns_migrated": 0, "reclaimed_bytes": 0}

    size_before = path.stat().st_size
    wal_before_path = Path(str(path) + "-wal")
    if wal_before_path.exists():
        size_before += wal_before_path.stat().st_size

    lock_path = path.with_name(path.name + ".migrate.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as guard:
        fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
        try:
            # Discard cached idle handles on the caller's store before exclusive DDL / VACUUM swap.
            if store is not None:
                idle = getattr(store, "_idle_connections", None)
                if idle is not None:
                    for slot in ("reader", "holder"):
                        holder = getattr(idle, slot, None)
                        if holder is not None and not holder.in_use:
                            holder.discard()

            threads_migrated = 0
            turns_migrated = 0
            items_verified = 0

            with closing(sqlite3.connect(path, timeout=30.0)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA journal_mode = WAL")
                db.execute("PRAGMA synchronous = NORMAL")
                db.execute("PRAGMA busy_timeout = 30000")

                tables = {
                    row[0]
                    for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }

                # Capture any Build-105 transitional generation + offset metadata BEFORE ensure_schema
                # replaces an incompatible thread_turns table.
                legacy_generations: list[tuple[str, str, int, int]] = []
                legacy_turn_spans: dict[str, list[tuple[int, int, int]]] = {}
                if "transcript_generations" in tables:
                    gen_cols = {r[1] for r in db.execute("PRAGMA table_info(transcript_generations)")}
                    if {"thread_id", "metadata", "turn_count", "item_count"} <= gen_cols:
                        legacy_generations = [
                            (str(r[0]), str(r[1] or "{}"), int(r[2] or 0), int(r[3] or 0))
                            for r in db.execute(
                                "SELECT thread_id, metadata, turn_count, item_count FROM transcript_generations ORDER BY thread_id"
                            ).fetchall()
                        ]
                if "thread_turns" in tables:
                    tt_cols = {r[1] for r in db.execute("PRAGMA table_info(thread_turns)")}
                    if "digest" in tt_cols and {"thread_id", "turn_seq", "full_offset", "full_length"} <= tt_cols:
                        for r in db.execute(
                            "SELECT thread_id, turn_seq, full_offset, full_length FROM thread_turns ORDER BY thread_id, turn_seq ASC"
                        ):
                            legacy_turn_spans.setdefault(str(r[0]), []).append((int(r[1]), int(r[2]), int(r[3])))

                with db:
                    ensure_schema(db)

                # 1. Recover any legacy flat <db>.transcripts directories if present.
                legacy_flat_dir = Path(str(path) + ".transcripts")

                class _MigrationStoreAdapter:
                    def __init__(self, db_file: Path, conn: sqlite3.Connection):
                        self.database_path = db_file
                        self._conn = conn

                    def reading(self):
                        from contextlib import nullcontext
                        return nullcontext()

                    def _connection(self):
                        from contextlib import nullcontext
                        return nullcontext(self._conn)

                adapter = _MigrationStoreAdapter(path, db)
                tstore = TranscriptStore(adapter)
                try:
                    if "browser_history" in tables:
                        cursor = db.execute("SELECT thread_id FROM browser_history ORDER BY thread_id")
                        thread_ids = [row[0] for row in cursor.fetchall()]
                        for tid in thread_ids:
                            row = db.execute(
                                "SELECT history_json FROM browser_history WHERE thread_id = ?",
                                (tid,),
                            ).fetchone()
                            if row is None:
                                continue
                            history = decode_history(row[0], db=db)
                            with db:
                                plan = tstore.prepare_turns_write(tid, history)
                                tstore.commit_turns_index(db, plan)
                            tstore.finalize_turns_commit(plan)

                            # Verify exact turn count and item count parity.
                            if isinstance(history, dict) and isinstance(history.get("turns"), list) and all(
                                isinstance(t, dict) and (t.get("items") is None or isinstance(t.get("items"), list))
                                for t in history["turns"]
                            ):
                                source_turns = history["turns"]
                                restored = tstore.read_full_history(tid)
                                if restored is None or not isinstance(restored.get("turns"), list):
                                    raise RuntimeError(f"Transcript verification failed for {tid}: missing restored history.")
                                restored_turns = restored["turns"]
                                if len(restored_turns) != len(source_turns):
                                    raise RuntimeError(
                                        f"Turn count mismatch for {tid}: {len(restored_turns)} != {len(source_turns)}"
                                    )
                                for seq, (src_t, dst_t) in enumerate(zip(source_turns, restored_turns)):
                                    src_items = len(src_t.get("items") or [])
                                    dst_items = len(dst_t.get("items") or [])
                                    if src_items != dst_items:
                                        raise RuntimeError(
                                            f"Item count mismatch for {tid} turn {seq}: {dst_items} != {src_items}"
                                        )
                                    items_verified += dst_items
                                turns_migrated += len(restored_turns)
                            threads_migrated += 1

                    if legacy_flat_dir.exists() and legacy_flat_dir.is_dir():
                        if legacy_generations:
                            for tid, metadata_raw, expected_turns, expected_items in legacy_generations:
                                if not tid or tstore.has_thread(tid, db=db):
                                    continue
                                try:
                                    meta_obj = json.loads(metadata_raw)
                                except ValueError:
                                    meta_obj = {}
                                digest_dir = legacy_flat_dir / hashlib.sha256(
                                    tid.encode("utf-8", "surrogatepass")
                                ).hexdigest()
                                full_candidate = digest_dir / "turns.full.jsonl"
                                recovered_turns = []
                                spans = legacy_turn_spans.get(tid) or []
                                if spans and full_candidate.exists():
                                    fd = os.open(full_candidate, os.O_RDONLY)
                                    try:
                                        for _, full_off, full_len in spans:
                                            raw_line = _pread_exact(fd, full_len, full_off)
                                            recovered_turns.append(json.loads(raw_line.decode("utf-8", "surrogatepass")))
                                    finally:
                                        os.close(fd)
                                elif full_candidate.exists():
                                    for line in full_candidate.read_bytes().splitlines():
                                        if line.strip():
                                            recovered_turns.append(json.loads(line.decode("utf-8", "surrogatepass")))
                                if expected_turns and len(recovered_turns) != expected_turns:
                                    raise RuntimeError(
                                        f"Transitional transcript turn count mismatch for {tid}: "
                                        f"{len(recovered_turns)} != {expected_turns}"
                                    )
                                actual_items = sum(len(t.get("items") or []) for t in recovered_turns if isinstance(t, dict))
                                if expected_items and actual_items != expected_items:
                                    raise RuntimeError(
                                        f"Transitional transcript item count mismatch for {tid}: "
                                        f"{actual_items} != {expected_items}"
                                    )
                                recovered_history = {
                                    **(meta_obj if isinstance(meta_obj, dict) else {}),
                                    "id": tid,
                                    "turns": recovered_turns,
                                }
                                with db:
                                    plan = tstore.prepare_turns_write(tid, recovered_history)
                                    tstore.commit_turns_index(db, plan)
                                tstore.finalize_turns_commit(plan)
                                restored = tstore.read_full_history(tid)
                                if restored is None or len(restored.get("turns", [])) != len(recovered_turns):
                                    raise RuntimeError(f"Flat transcript verification failed for {tid}")
                                threads_migrated += 1
                                turns_migrated += len(recovered_turns)
                                items_verified += actual_items
                        else:
                            for entry in sorted(legacy_flat_dir.iterdir()):
                                if not entry.is_dir():
                                    continue
                                full_candidate = (
                                    entry / "turns.full.jsonl"
                                    if (entry / "turns.full.jsonl").exists()
                                    else entry / "turns.jsonl"
                                )
                                meta_candidate = entry / "meta.json"
                                if not full_candidate.exists() and not meta_candidate.exists():
                                    continue
                                meta_obj = {}
                                if meta_candidate.exists():
                                    try:
                                        meta_obj = json.loads(meta_candidate.read_text(encoding="utf-8"))
                                    except (OSError, ValueError):
                                        meta_obj = {}
                                tid = (meta_obj.get("id") if isinstance(meta_obj, dict) else None) or entry.name
                                if not tid or tstore.has_thread(tid, db=db):
                                    continue
                                recovered_turns = []
                                if full_candidate.exists():
                                    for line in full_candidate.read_bytes().splitlines():
                                        if line.strip():
                                            recovered_turns.append(json.loads(line.decode("utf-8", "surrogatepass")))
                                recovered_history = {**(meta_obj if isinstance(meta_obj, dict) else {}), "id": tid, "turns": recovered_turns}
                                with db:
                                    plan = tstore.prepare_turns_write(tid, recovered_history)
                                    tstore.commit_turns_index(db, plan)
                                tstore.finalize_turns_commit(plan)
                                restored = tstore.read_full_history(tid)
                                if restored is None or len(restored.get("turns", [])) != len(recovered_turns):
                                    raise RuntimeError(f"Flat transcript verification failed for {tid}")
                                threads_migrated += 1
                                turns_migrated += len(recovered_turns)

                    # 2. Backfill search.sqlite3 cleanly from turns.compact.jsonl + work_threads.
                    search_path = search_database_path(path)
                    rebuild_search = not search_path.exists()
                    if search_path.exists():
                        try:
                            with closing(sqlite3.connect(search_path.as_uri() + "?mode=ro", uri=True)) as sdb:
                                s_objs = {
                                    r[0]
                                    for r in sdb.execute(
                                        "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
                                    )
                                }
                                if "search_control" in s_objs or "search_turns" not in s_objs or "search_fts" not in s_objs:
                                    rebuild_search = True
                        except sqlite3.Error:
                            rebuild_search = True

                    if rebuild_search:
                        for suffix in ("", "-wal", "-shm"):
                            Path(str(search_path) + suffix).unlink(missing_ok=True)
                        with closing(sqlite3.connect(search_path, timeout=15.0)) as sdb:
                            sdb.execute("PRAGMA journal_mode = WAL")
                            sdb.execute("PRAGMA synchronous = NORMAL")
                            with sdb:
                                sdb.executescript(SEARCH_SCHEMA)

                    sstore = SearchStore(path)
                    try:
                        sstore._ensure_initialized()
                        indexed = sstore.indexed_thread_ids()
                        with closing(sqlite3.connect(sstore.path, timeout=30.0)) as sdb:
                            sdb.execute("PRAGMA journal_mode = WAL")
                            sdb.execute("PRAGMA synchronous = NORMAL")
                            sdb.execute("PRAGMA busy_timeout = 30000")
                            if "work_threads" in tables:
                                wt_cols = {r[1] for r in db.execute("PRAGMA table_info(work_threads)")}
                                domain_expr = "domain" if "domain" in wt_cols else "''"
                                req_expr = "original_request" if "original_request" in wt_cols else "''"
                                wt_rows = db.execute(
                                    f"SELECT thread_id, title, {domain_expr} AS domain, {req_expr} AS original_request FROM work_threads"
                                ).fetchall()
                                with sdb:
                                    for wrow in wt_rows:
                                        sstore._upsert_metadata_on_connection(
                                            sdb,
                                            wrow["thread_id"],
                                            wrow["title"] or "",
                                            wrow["domain"] or "",
                                            wrow["original_request"] or "",
                                        )
                            distinct_tids = [
                                r[0]
                                for r in db.execute("SELECT DISTINCT thread_id FROM thread_turns ORDER BY thread_id")
                            ]
                            for tid in distinct_tids:
                                if tid in indexed and not rebuild_search:
                                    continue
                                rows = db.execute(
                                    """SELECT turn_seq, compact_offset, compact_length, file_generation
                                       FROM thread_turns WHERE thread_id = ? AND status != 'inProgress'
                                       ORDER BY turn_seq""", (tid,)).fetchall()
                                pairs = [(row["turn_seq"], json.loads(line.decode("utf-8", "surrogatepass")))
                                         for row, line in zip(rows, read_generation_rows(
                                             tstore.directory_for(tid), rows, "compact"))]
                                if pairs:
                                    with sdb:
                                        sstore._upsert_turns_on_connection(sdb, tid, pairs)
                    finally:
                        sstore.close()

                    # 3. Drop legacy history, projection payload, and 24-table search objects.
                    schema_objects = db.execute(
                        """SELECT type, name FROM sqlite_master
                           WHERE name NOT LIKE 'sqlite_%'
                           ORDER BY CASE type WHEN 'trigger' THEN 0 WHEN 'view' THEN 1 WHEN 'index' THEN 2 ELSE 3 END"""
                    ).fetchall()
                    dropped_objects = []
                    with db:
                        for obj_type, obj_name in schema_objects:
                            if _should_drop_object(obj_name):
                                kind_sql = obj_type.upper()
                                if kind_sql in {"TRIGGER", "VIEW", "INDEX", "TABLE"}:
                                    db.execute(f'DROP {kind_sql} IF EXISTS "{obj_name}"')
                                    dropped_objects.append(obj_name)

                    if legacy_flat_dir.exists():
                        shutil.rmtree(legacy_flat_dir, ignore_errors=True)

                    # Prune completed ephemeral read-only model/limit queries, historical wire receipts,
                    # and embedded blob copies inside aged completed submission receipts.
                    import time as _time
                    now_ts = _time.time()
                    with db:
                        if "app_control_requests" in tables:
                            db.execute(
                                """DELETE FROM app_control_requests
                                   WHERE operation IN ('models', 'provider-limits')
                                     AND status IN ('completed', 'failed', 'cancelled')
                                     AND updated_at < ?""",
                                (now_ts - 3600.0,),
                            )
                        if "coordinator_commands" in tables:
                            if "coordinator_channels" in tables:
                                db.execute(
                                    """DELETE FROM coordinator_commands
                                       WHERE outcome IN ('written', 'rejected')
                                         AND channel NOT IN (
                                             SELECT channel FROM coordinator_channels WHERE closed = 0
                                         )"""
                                )
                            db.execute(
                                """DELETE FROM coordinator_commands
                                   WHERE operation = 'write' AND outcome = 'written'
                                     AND rowid <= COALESCE((SELECT MAX(rowid) - 500 FROM coordinator_commands), 0)"""
                            )
                        if "browser_submission_receipts" in tables:
                            bsr_cols = {r[1] for r in db.execute("PRAGMA table_info(browser_submission_receipts)")}
                            if {"state", "updated_at", "payload_json", "result_json"} <= bsr_cols:
                                db.execute(
                                    """UPDATE browser_submission_receipts
                                       SET payload_json = '{}',
                                           result_json = CASE
                                               WHEN result_json IS NOT NULL AND LENGTH(result_json) > 1024 THEN json_object(
                                                   'turn', CASE
                                                       WHEN json_extract(result_json, '$.turn.id') IS NOT NULL
                                                           THEN json_object('id', json_extract(result_json, '$.turn.id'))
                                                       ELSE NULL
                                                   END,
                                                   'turnId', json_extract(result_json, '$.turnId'),
                                                   'acceptedMessage', json_extract(result_json, '$.acceptedMessage')
                                               )
                                               ELSE result_json
                                           END
                                       WHERE state = 'completed' AND updated_at < ?
                                         AND (LENGTH(payload_json) > 256 OR LENGTH(COALESCE(result_json, '')) > 1024)""",
                                    (now_ts - 86400.0,),
                                )

                    # 4. VACUUM INTO '<db>.compacted' + atomic swap under exclusive lock.
                    compacted_path = Path(str(path) + ".compacted")
                    for suffix in ("", "-wal", "-shm"):
                        Path(str(compacted_path) + suffix).unlink(missing_ok=True)
                    if compact:
                        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        escaped = str(compacted_path).replace("'", "''")
                        db.execute(f"VACUUM INTO '{escaped}'")
                finally:
                    tstore.close()

            if compact:
                compacted_path = Path(str(path) + ".compacted")
                with closing(sqlite3.connect(compacted_path, timeout=15.0)) as cdb:
                    cdb.execute("PRAGMA journal_mode = WAL")
                    cdb.execute("PRAGMA synchronous = NORMAL")
                    cdb.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                for suffix in ("-wal", "-shm"):
                    Path(str(compacted_path) + suffix).unlink(missing_ok=True)
                try:
                    os.chmod(compacted_path, 0o600)
                except OSError:
                    pass
                for suffix in ("-wal", "-shm"):
                    Path(str(path) + suffix).unlink(missing_ok=True)
                os.replace(compacted_path, path)
                for suffix in ("", "-wal", "-shm"):
                    Path(str(compacted_path) + suffix).unlink(missing_ok=True)

            if store is not None:
                idle = getattr(store, "_idle_connections", None)
                if idle is not None:
                    for slot in ("reader", "holder"):
                        holder = getattr(idle, slot, None)
                        if holder is not None and not holder.in_use:
                            holder.discard()
                if getattr(store, "_transcript_store", None) is not None:
                    store._transcript_store._index_cache.clear()
                    store._transcript_store._meta_cache.clear()

            size_after = path.stat().st_size
            wal_after_path = Path(str(path) + "-wal")
            if wal_after_path.exists():
                size_after += wal_after_path.stat().st_size

            return {
                "migrated": True,
                "threads_migrated": threads_migrated,
                "turns_migrated": turns_migrated,
                "items_verified": items_verified,
                "dropped_objects": dropped_objects,
                "bytes_before": size_before,
                "bytes_after": size_after,
                "reclaimed_bytes": max(0, size_before - size_after),
            }
        finally:
            fcntl.flock(guard.fileno(), fcntl.LOCK_UN)
            lock_path.unlink(missing_ok=True)


def migrate_if_needed(store: Any) -> dict[str, Any] | None:
    if getattr(store, "read_only", False):
        return None
    if not needs_migration(store.database_path):
        return None
    return migrate_database(store.database_path, store=store, compact=True)

