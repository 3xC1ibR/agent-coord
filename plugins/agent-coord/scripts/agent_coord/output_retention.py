"""Bounded retention of streamed command output.

A command can print tens of megabytes. Conversation state keeps a bounded
display of each output -- its first ``HEAD_CHARACTERS`` and its last
``TAIL_CHARACTERS`` -- with counts that describe what was omitted. The complete
output is written once, in order, to a file beside the conversation transcript
(``outputs/<digest>.txt``, keyed by turn and item) and is read back in
bounded ranges.

Accumulation costs time proportional to the characters received: deltas are
kept as chunks and the display is rebuilt only after ``RENDER_INTERVAL``
further characters, or when a reader asks for it.

Storage fault contract (for this module and transcript_store):

Invariants, under normal execution, process exit, handover to another runtime,
and any single transient I/O fault:
  * A complete output is served only when its size and SHA-256 match the item's
    record (or, without a SHA-256, when one stream of the revision the record
    names is reconstructed whole). Wrong or stale bytes are never certified.
  * Time is linear in the characters received. Memory is bounded: by a constant
    plus a small multiple of the largest single provider frame, which the
    receiving path holds whole anyway.
  * No turn state is lost relative to bf522f9: the turn and its bounded display
    (head and tail, 65,536 characters) are kept. Committed rows are never ahead
    of the live journal a reader merges over them, so no reader sees a
    superseded state.

Best effort, under persistent or compound faults of the auxiliary raw-output
storage (directories that cannot be listed, metadata calls failing after writes,
a live journal that cannot be written, a full disk followed by an exit during a
repair): the complete download of a shortened output may become unavailable (not
certified; the request fails cleanly). A save waits, retrying, while its live
journal cannot be written. Frames received since the last successful journal
write are held in memory until the journal is repaired (by the next frame after
the retry delay, or by a save), so a crash during such faults reopens the turn
as last written. No reader is ever served a superseded state.
"""
from __future__ import annotations

import hashlib
import os
import threading
import uuid
from collections import deque
from pathlib import Path
from typing import Callable

HEAD_CHARACTERS = 16_384
TAIL_CHARACTERS = 49_152
RETAINED_CHARACTERS = HEAD_CHARACTERS + TAIL_CHARACTERS
# Displays up to this length are rebuilt on every delta, so ordinary command
# output stays exact while it streams. Longer displays are rebuilt after this
# many new characters, which bounds the copying per received character.
RENDER_INTERVAL = 8_192
WRITE_BATCH_BYTES = 1 << 20
INLINE_FLUSH_BYTES = 8 << 20
RETENTION_FIELD = "outputRetention"
# A download is served only when the file has exactly this size and SHA-256.
STORED_FIELDS = ("storedBytes", "storedSha256")
# A streaming output's file as published for a handover; never served, only continued.
CHECKPOINT_FIELDS = ("checkpointBytes", "checkpointSha256", "checkpointCharacters")
# Names the streamed revision a record describes (see ``OutputAccumulator.revision``).
REVISION_FIELD = "outputRevision"
# SHA-256 of every character a streamed revision received from its beginning, so
# journal recovery certifies only the revision a record describes.
RECEIVED_DIGEST_FIELD = "receivedSha256"
# Command output, and string tool results of the other providers.
RETAINED_FIELDS = ("aggregatedOutput", "result")
OUTPUT_DIRECTORY = "outputs"


def omission_notice(characters: int) -> str:
    return f"\n\n[{characters:,} characters omitted]\n\n"


def output_file_name(turn_id: str, item_id: str) -> str:
    # Some providers number items per turn, so the turn is part of the key.
    key = f"{turn_id}\0{item_id}".encode("utf-8", "surrogatepass")
    return hashlib.sha256(key).hexdigest()[:40] + ".txt"


def output_path(directory: Path, turn_id: str, item_id: str) -> Path:
    """The base path of an item's outputs; each published output is named by its SHA-256."""
    return directory / OUTPUT_DIRECTORY / output_file_name(turn_id, item_id)


def published_path(path: Path, digest: str) -> Path:
    """Where the output with this SHA-256 is published, beside ``path``.

    Outputs are addressed by content, so publishing one revision never replaces another.
    """
    path = Path(path)
    return path.with_name(f"{path.stem}.{digest}{path.suffix}")


def retention_record(characters: int, head: int, tail: int, stored_bytes: int | None) -> dict:
    record = {
        "characters": characters,
        "headCharacters": head,
        "tailCharacters": tail,
        "omittedCharacters": characters - head - tail,
    }
    if stored_bytes is not None:
        record["storedBytes"] = stored_bytes
    return record


def mark_stored(record: dict, size: int, digest: str) -> dict:
    """Record the published complete output's size and SHA-256 (hexadecimal)."""
    for field in CHECKPOINT_FIELDS:
        record.pop(field, None)
    record.pop("contentSha256", None)
    record.pop(RECEIVED_DIGEST_FIELD, None)
    record["storedBytes"] = size
    record["storedSha256"] = digest
    return record


def unmark_stored(record) -> bool:
    """Remove a download record; returns whether one was present."""
    if not isinstance(record, dict):
        return False
    present = "storedBytes" in record
    for field in STORED_FIELDS:
        record.pop(field, None)
    return present


def promote_checkpoint(record) -> bool:
    """A finished output whose checkpoint holds every counted character is stored as that file."""
    if not isinstance(record, dict) or "storedBytes" in record:
        return False
    if record.get("checkpointCharacters") != record.get("characters") \
            or not isinstance(record.get("checkpointBytes"), int) or not isinstance(record.get("checkpointSha256"), str):
        return False
    mark_stored(record, record["checkpointBytes"], record["checkpointSha256"])
    return True


def handle_digest(handle) -> str:
    """SHA-256 (hexadecimal) of an open binary file, read in bounded blocks from its start."""
    digest = hashlib.sha256()
    handle.seek(0)
    for block in iter(lambda: handle.read(WRITE_BATCH_BYTES), b""):
        digest.update(block)
    handle.seek(0)
    return digest.hexdigest()


def file_digest(path: Path) -> str | None:
    """SHA-256 (hexadecimal) of a file, read in bounded blocks."""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(WRITE_BATCH_BYTES), b""):
                digest.update(block)
    except OSError:
        return None
    return digest.hexdigest()


def holds_published(target: Path, size: int, digest: str) -> bool:
    """Whether the file at a content address holds exactly the output with this size and SHA-256.

    The name alone does not prove the contents: a damaged file is read in full and replaced.
    """
    try:
        if os.stat(target).st_size != size:
            return False
    except OSError:
        return False
    return file_digest(target) == digest


def bounded_display(text: str) -> tuple[str, dict | None]:
    """Return the display of a complete output and its retention record, if shortened."""
    if len(text) <= RETAINED_CHARACTERS:
        return text, None
    head, tail = text[:HEAD_CHARACTERS], text[-TAIL_CHARACTERS:]
    omitted = len(text) - HEAD_CHARACTERS - TAIL_CHARACTERS
    return head + omission_notice(omitted) + tail, retention_record(len(text), HEAD_CHARACTERS, TAIL_CHARACTERS, None)


class OutputFile:
    """Append-only writer for one complete output, published by atomic rename to
    its content address (``published_path``).

    Neither construction nor ``write`` touches the disk, so callers may hold
    their own locks; ``flush`` opens the file and performs the I/O and should
    run after those locks are released when ``due``. With ``inline_flush``,
    buffering beyond ``INLINE_FLUSH_BYTES`` flushes from ``write`` so memory
    stays bounded for callers that never flush. A failed write keeps what the
    partial file holds as ``.salvaged`` evidence; later writes are ignored and
    ``finish`` raises ``OSError``. A writer can continue a file published
    earlier (``continue_published``).
    """

    # Directories whose stopped-process partial files this process has salvaged.
    _swept_directories: set[str] = set()
    _swept_lock = threading.Lock()

    def __init__(self, path: Path, *, inline_flush: bool = True) -> None:
        self.path = Path(path)
        # The owning process is part of the name, so a stopped process's partial files can be removed.
        self.partial = self.path.with_name(f"{self.path.name}.{os.getpid()}.{uuid.uuid4().hex}.partial")
        self.inline_flush = inline_flush
        self.fd: int | None = None
        # Whether the partial file was created; a released descriptor reopens it for appending.
        self.opened = False
        self.closed = False
        self.published = False
        self.seed: tuple[int, str] | None = None
        self.pending: list[bytes] = []
        self.pending_bytes = 0
        # Bytes accepted by write(), whether or not flushed yet; the hash covers flushed bytes in order.
        self.size = 0
        self.hash = hashlib.sha256()
        self.pending_lock = threading.Lock()
        self.io_lock = threading.Lock()

    def continue_published(self, size: int, digest: str) -> None:
        """Begin with the published file at ``path``, which must have this size and SHA-256."""
        with self.pending_lock:
            self.seed = (size, digest)
            self.size += size

    @property
    def due(self) -> bool:
        return self.pending_bytes >= WRITE_BATCH_BYTES

    def write(self, text: str) -> None:
        if text:
            self.write_encoded(text.encode("utf-8", "surrogatepass"))

    def write_encoded(self, data: bytes) -> None:
        """Accept UTF-8 bytes already encoded by the caller."""
        if not data:
            return
        with self.pending_lock:
            if self.closed:
                return
            self.pending.append(data)
            self.pending_bytes += len(data)
            self.size += len(data)
            overdue = self.inline_flush and self.pending_bytes >= INLINE_FLUSH_BYTES
        if overdue:
            try:
                self.flush()
            except OSError:
                pass  # The writer has failed; finish() reports it.

    def digest(self) -> bytes | None:
        """SHA-256 of every accepted byte, or None after a failure. May read a continued file."""
        with self.io_lock:
            if self.seed is not None:
                try:
                    self._flush_locked()
                except OSError:
                    return None
            with self.pending_lock:
                if self.closed:
                    return None
                digest = self.hash.copy()
                for data in self.pending:
                    digest.update(data)
                return digest.digest()

    def _open_locked(self) -> int:
        if self.fd is None:
            if self.opened:
                self.fd = os.open(self.partial, os.O_WRONLY | os.O_APPEND)
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._salvage_stopped_partials()
                self.fd = os.open(self.partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                self.opened = True
        return self.fd

    def _salvage_stopped_partials(self) -> None:
        """Keep partial files whose writing process stopped as evidence; they are never served.

        Each directory is swept once per process, so opening many writers stays linear.
        """
        directory = str(self.path.parent)
        with OutputFile._swept_lock:
            if directory in OutputFile._swept_directories:
                return
            OutputFile._swept_directories.add(directory)
        for partial in self.path.parent.glob("*.partial"):
            parts = partial.name.split(".")
            try:
                owner = int(parts[-3])
            except (IndexError, ValueError):
                continue
            if owner == os.getpid() or _process_running(owner):
                continue
            try:
                os.replace(partial, partial.with_name(partial.name[:-len(".partial")] + ".salvaged"))
            except OSError:
                continue

    def _write_all(self, fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            count = os.write(fd, view)
            view = view[count:]

    def _seed_locked(self, fd: int) -> None:
        size, expected = self.seed
        digest = hashlib.sha256()
        copied = 0
        with open(published_path(self.path, expected), "rb") as source:
            for block in iter(lambda: source.read(WRITE_BATCH_BYTES), b""):
                digest.update(block)
                self._write_all(fd, block)
                copied += len(block)
        if copied != size or digest.hexdigest() != expected:
            raise OSError("The published output changed before it could be continued.")
        self.hash = digest
        self.seed = None

    def _flush_locked(self) -> None:
        with self.pending_lock:
            if self.closed:
                raise OSError("The output file was closed or could not be written.")
            data = b"".join(self.pending)
            self.pending, self.pending_bytes = [], 0
        try:
            fd = self._open_locked()
            if self.seed is not None:
                self._seed_locked(fd)
            self._write_all(fd, data)
            self.hash.update(data)
        except OSError:
            self._fail()
            raise

    def flush(self) -> None:
        with self.io_lock:
            self._flush_locked()

    def release(self) -> None:
        """Write buffered bytes and close the descriptor; a later write reopens the partial file."""
        with self.io_lock:
            if self.closed and not self.published:
                raise OSError("The output file was closed or could not be written.")
            if self.pending_bytes or self.seed is not None:
                self._flush_locked()
            with self.pending_lock:
                fd, self.fd = self.fd, None
            if fd is not None:
                os.close(fd)

    def finish(self) -> tuple[int, str]:
        """Publish the complete output at its content address; return its size and SHA-256.

        An output already published with these exact bytes is kept. On
        failure nothing is published; written bytes are kept as evidence.
        """
        with self.io_lock:
            try:
                self._flush_locked()
                digest = self.hash.hexdigest()
                with self.pending_lock:
                    fd, self.fd, self.closed = self.fd, None, True
                if fd is not None:
                    os.close(fd)
                elif not self.opened:
                    # Nothing was written (an empty output): create the partial file to publish.
                    os.close(os.open(self.partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                target = published_path(self.path, digest)
                if holds_published(target, self.size, digest):
                    os.unlink(self.partial)
                else:
                    os.replace(self.partial, target)
                self.published = True
            except BaseException:
                self._fail()
                raise
        return self.size, digest

    def abandon(self, *, keep: bool = False) -> None:
        """Stop writing. With ``keep`` every accepted byte is kept as ``.salvaged`` evidence."""
        with self.io_lock:
            if keep:
                try:
                    self._flush_locked()
                except OSError:
                    return  # The failure already kept what was written.
            self._fail(keep=keep)

    def _fail(self, *, keep: bool = True) -> None:
        """Close the file and discard buffered bytes; keep written bytes as evidence or remove them."""
        with self.pending_lock:
            fd, self.fd, self.closed = self.fd, None, True
            self.pending, self.pending_bytes = [], 0
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if keep and self.partial.stat().st_size > 0:
                os.replace(self.partial, self.partial.with_name(self.partial.name[:-len(".partial")] + ".salvaged"))
            else:
                self.partial.unlink()
        except OSError:
            pass


def _process_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


# Long text is encoded in slices so no complete encoded copy is ever held.
ENCODE_SLICE_CHARACTERS = 1 << 20


def encoded_slices(text: str):
    for start in range(0, len(text), ENCODE_SLICE_CHARACTERS):
        yield text[start:start + ENCODE_SLICE_CHARACTERS].encode("utf-8", "surrogatepass")


def text_digest(text: str) -> tuple[int, bytes]:
    """UTF-8 size and SHA-256 of ``text``, computed slice by slice."""
    digest, size = hashlib.sha256(), 0
    for data in encoded_slices(text):
        digest.update(data)
        size += len(data)
    return size, digest.digest()


def store_complete_output(path: Path, text: str) -> tuple[int, str]:
    """Publish one complete output at its content address; return its byte size and SHA-256.

    An output already published with these bytes is kept, so the same output
    is written once; no other revision is ever replaced.
    """
    size, digest = text_digest(text)
    if holds_published(published_path(path, digest.hex()), size, digest.hex()):
        return size, digest.hex()
    writer = OutputFile(path)
    try:
        for start in range(0, len(text), ENCODE_SLICE_CHARACTERS):
            writer.write(text[start:start + ENCODE_SLICE_CHARACTERS])
        return writer.finish()
    except BaseException:
        writer.abandon()
        raise


class OutputAccumulator:
    """Linear-time accumulation of one streamed output with a bounded display.

    The first ``HEAD_CHARACTERS`` are kept, then a queue of recent chunks of at
    least ``TAIL_CHARACTERS``. Characters between them are counted and written
    to ``writer`` when one is supplied; nothing else retains them.
    """

    __slots__ = ("total", "head_parts", "head_characters", "head_text", "tail", "tail_characters",
                 "writer", "writer_factory", "complete", "unrendered", "rendered_characters", "checkpoint_fields",
                 "revision", "received")

    def __init__(self, writer_factory: Callable[[], OutputFile] | None = None) -> None:
        self.total = 0
        self.head_parts: list[str] = []
        self.head_characters = 0
        self.head_text: str | None = None
        self.tail: deque[str] = deque()
        self.tail_characters = 0
        self.writer: OutputFile | None = None
        self.writer_factory = writer_factory
        # False once characters were received that this process never saw,
        # such as a display restored after a restart; the file would be partial.
        self.complete = True
        self.unrendered = 0
        self.rendered_characters = 0
        # The published file a handover left; repeated in records until the output is finished.
        self.checkpoint_fields: dict | None = None
        # Identifies this revision of the output in its records, so a file or a recovery
        # finished for one revision is never attributed to another of the same length.
        self.revision = uuid.uuid4().hex
        # Hash of every received character; None once characters this process never saw are counted.
        self.received = hashlib.sha256()

    @classmethod
    def resume(cls, display, retention, writer_factory=None) -> "OutputAccumulator":
        """Continue from a saved display and its retention record."""
        accumulator = cls(writer_factory)
        if not isinstance(display, str) or not display:
            return accumulator
        record = retention if isinstance(retention, dict) else None
        omitted = record.get("omittedCharacters") if record else None
        if isinstance(omitted, int) and omitted > 0:
            head = min(int(record.get("headCharacters") or 0), len(display))
            tail = min(int(record.get("tailCharacters") or 0), len(display) - head)
            accumulator.head_text = display[:head]
            accumulator.head_parts = [accumulator.head_text]
            accumulator.head_characters = head
            if tail:
                accumulator.tail.append(display[-tail:])
            accumulator.tail_characters = tail
            accumulator.total = int(record.get("characters") or head + tail + omitted)
            accumulator.complete = False
            accumulator.received = None
            accumulator.rendered_characters = len(display)
            accumulator._continue_file(record)
            return accumulator
        accumulator.append(display)
        accumulator.unrendered = 0
        accumulator.rendered_characters = len(display)
        return accumulator

    def _continue_file(self, record: dict) -> None:
        """Continue the published file holding every character counted so far, if there is one."""
        if self.writer_factory is None:
            return
        if record.get("checkpointCharacters") == self.total and isinstance(record.get("checkpointBytes"), int) \
                and isinstance(record.get("checkpointSha256"), str):
            size, digest = record["checkpointBytes"], record["checkpointSha256"]
            self.checkpoint_fields = {field: record[field] for field in CHECKPOINT_FIELDS}
        elif isinstance(record.get("storedBytes"), int) and isinstance(record.get("storedSha256"), str) \
                and "storedCharacters" not in record:
            size, digest = record["storedBytes"], record["storedSha256"]
        else:
            # Characters received before this process are missing; what arrives
            # now is still written, as evidence that is never served as complete.
            self.writer = self.writer_factory()
            return
        self.writer = self.writer_factory()
        self.writer.continue_published(size, digest)
        self.complete = True

    def checkpoint(self) -> dict | None:
        """Publish the output received so far and keep streaming into a continuation of it.

        Returns the checkpoint fields a record carries across a handover. Performs I/O.
        """
        if self.writer is None or not self.complete:
            return None
        writer = self.writer
        size, digest = writer.finish()
        self.writer = self.writer_factory() if self.writer_factory is not None else None
        if self.writer is not None:
            self.writer.continue_published(size, digest)
        self.checkpoint_fields = {"checkpointBytes": size, "checkpointSha256": digest,
                                  "checkpointCharacters": self.total}
        return dict(self.checkpoint_fields)

    def _contents(self) -> str:
        """Every character received; valid only while nothing was omitted."""
        return "".join(self.head_parts) + "".join(self.tail)

    def append(self, delta: str) -> None:
        count = len(delta)
        if not count:
            return
        if self.writer is None and self.complete and self.writer_factory is not None \
                and self.total + count > RETAINED_CHARACTERS:
            # Everything received so far is still retained: write it, then stream.
            self.writer = self.writer_factory()
            self.writer.write(self._contents())
        data = delta.encode("utf-8", "surrogatepass")
        if self.received is not None:
            self.received.update(data)
        if self.writer is not None:
            self.writer.write_encoded(data)
        self.total += count
        self.unrendered += count
        if self.head_characters < HEAD_CHARACTERS:
            take = HEAD_CHARACTERS - self.head_characters
            piece = delta[:take]
            self.head_parts.append(piece)
            self.head_characters += len(piece)
            delta = delta[take:]
            if self.head_characters >= HEAD_CHARACTERS:
                self.head_text = "".join(self.head_parts)
                self.head_parts = [self.head_text]
            if not delta:
                return
        if len(delta) >= TAIL_CHARACTERS:
            self.tail.clear()
            delta = delta[-TAIL_CHARACTERS:]
            self.tail_characters = 0
        self.tail.append(delta)
        self.tail_characters += len(delta)
        while self.tail and self.tail_characters - len(self.tail[0]) >= TAIL_CHARACTERS:
            self.tail_characters -= len(self.tail.popleft())

    def due(self) -> bool:
        """Whether the display should be rebuilt now to stay current."""
        return self.unrendered > 0 and (
            self.rendered_characters + self.unrendered <= RENDER_INTERVAL
            or self.unrendered >= RENDER_INTERVAL
        )

    def tail_text(self) -> str:
        joined = "".join(self.tail)
        if self.total > RETAINED_CHARACTERS and len(joined) > TAIL_CHARACTERS:
            joined = joined[-TAIL_CHARACTERS:]
        # Keep one chunk of at most the retained tail, so rebuilding never grows it.
        if len(self.tail) != 1 or self.tail[0] is not joined:
            self.tail = deque([joined])
            self.tail_characters = len(joined)
        return joined

    def render(self) -> tuple[str, dict | None]:
        """Return the bounded display and, when shortened, its retention record."""
        head = self.head_text if self.head_text is not None else "".join(self.head_parts)
        tail = self.tail_text()
        omitted = self.total - len(head) - len(tail)
        self.unrendered = 0
        if omitted <= 0:
            display = head + tail
            self.rendered_characters = len(display)
            return display, None
        display = head + omission_notice(omitted) + tail
        self.rendered_characters = len(display)
        # The size of the complete output is recorded once its file is published.
        record = retention_record(self.total, len(head), len(tail), None)
        record[REVISION_FIELD] = self.revision
        if self.received is not None and self.complete:
            record[RECEIVED_DIGEST_FIELD] = self.received.copy().hexdigest()
        if self.checkpoint_fields:
            record.update(self.checkpoint_fields)
        return display, record

    def matches(self, text: str) -> bool:
        """Whether ``text`` is exactly the complete output written to this accumulator's file."""
        if len(text) != self.total or not self.complete or self.writer is None:
            return False
        digest = self.writer.digest()
        return digest is not None and text_digest(text)[1] == digest

    def due_writer(self) -> OutputFile | None:
        """The writer, when it holds a batch that should be flushed outside the caller's locks."""
        writer = self.writer
        return writer if writer is not None and writer.due else None

    def finish(self) -> tuple[int, str] | None:
        """Publish the complete output file, if one was written; return its size and SHA-256."""
        if self.writer is None:
            return None
        writer, self.writer = self.writer, None
        if not self.complete:
            writer.abandon(keep=True)
            return None
        return writer.finish()

    def abandon(self, *, keep: bool = True) -> None:
        """Stop writing; received bytes are kept as evidence unless ``keep`` is False."""
        if self.writer is not None:
            self.writer.abandon(keep=keep)
            self.writer = None


def apply_display(item: dict, field: str, display: str, retention: dict | None) -> None:
    item[field] = display
    if retention is None:
        item.pop(RETENTION_FIELD, None)
    else:
        item[RETENTION_FIELD] = retention


def received_characters(item: dict) -> int:
    """Characters of output an item's display accounts for."""
    record = item.get(RETENTION_FIELD)
    if isinstance(record, dict) and isinstance(record.get("characters"), int):
        return record["characters"]
    value = item.get("result", item.get("aggregatedOutput"))
    return len(value) if isinstance(value, str) else 0


def stale_output_refresh(current: dict | None, item: dict) -> bool:
    """Whether a refresh of streamed output (``outputRefresh``) must not replace ``current``.

    A refresh never reopens an item that has since finished, and never replaces a display
    captured later (by sequence when the provider numbers them) or of more received output.
    Live application and journal replay apply the same rule.
    """
    if not isinstance(current, dict) or current.get("status") != "inProgress":
        return True
    sequence, current_sequence = item.get("outputSequence"), current.get("outputSequence")
    return ((isinstance(sequence, int) and isinstance(current_sequence, int) and sequence < current_sequence)
            or received_characters(item) < received_characters(current))


def unstored_output_items(params) -> list[str]:
    """Identities of items in a provider frame whose complete output could not be stored.

    Such a record carries ``contentSha256`` without ``storedBytes``; only the
    frame itself still holds the complete output.
    """
    if not isinstance(params, dict):
        return []
    turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
    items = [params["item"]] if isinstance(params.get("item"), dict) else []
    items.extend(entry for entry in turn.get("items") or [] if isinstance(entry, dict))
    return [str(entry.get("id")) for entry in items
            if isinstance(entry.get(RETENTION_FIELD), dict) and "contentSha256" in entry[RETENTION_FIELD]
            and "storedBytes" not in entry[RETENTION_FIELD]]


# A complete output kept as journal evidence is written in lines of at most this many characters.
EVIDENCE_CHUNK_CHARACTERS = 1 << 18


def frame_outputs(params, item_ids) -> list[tuple[str, str, str]]:
    """(turn, item, complete output) of the shortened outputs of ``item_ids`` in a provider frame."""
    if not isinstance(params, dict) or not item_ids:
        return []
    turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
    turn_id = str(params.get("turnId") or turn.get("id") or "")
    items = [params["item"]] if isinstance(params.get("item"), dict) else []
    items.extend(entry for entry in turn.get("items") or [] if isinstance(entry, dict))
    outputs = []
    for item in items:
        if str(item.get("id")) not in item_ids:
            continue
        value = next((item[field] for field in RETAINED_FIELDS
                      if isinstance(item.get(field), str) and len(item[field]) > RETAINED_CHARACTERS), None)
        if value is not None:
            outputs.append((turn_id, str(item["id"]), value))
    return outputs


def is_display(item: dict, value) -> bool:
    """Whether ``value`` is a display this module already shortened, described by ``item``'s record."""
    record = item.get(RETENTION_FIELD)
    if not isinstance(record, dict) or not isinstance(value, str):
        return False
    omitted = record.get("omittedCharacters")
    head, tail = record.get("headCharacters"), record.get("tailCharacters")
    return (isinstance(omitted, int) and omitted > 0 and isinstance(head, int) and isinstance(tail, int)
            and len(value) == head + tail + len(omission_notice(omitted)))


def retain_item(item, store: Callable[[str, str], int | None] | None = None,
                accumulator: OutputAccumulator | None = None, fields: tuple[str, ...] = RETAINED_FIELDS):
    """Return ``item`` with oversized output fields replaced by bounded displays.

    ``store(item_id, text)`` writes a complete output and returns its byte size and SHA-256.
    An ``accumulator`` whose file holds exactly the same output supplies that
    file instead, so the output is not written twice. When the final value is
    shorter than what streamed, the streamed file is kept as evidence and
    ``storedCharacters`` records its length. The argument is not changed.
    """
    if not isinstance(item, dict):
        return item
    retained = item
    for field in fields:
        value = item.get(field)
        if accumulator is not None and value is None and accumulator.total:
            # A completion without the field keeps what was streamed.
            display, record = finished_display(accumulator)
            retained = {**retained, field: display}
            if record is None:
                retained.pop(RETENTION_FIELD, None)
            else:
                retained[RETENTION_FIELD] = record
            accumulator = None
            continue
        streamed = (accumulator is not None and accumulator.writer is not None and accumulator.complete)
        if isinstance(value, str) and len(value) > RETAINED_CHARACTERS and not is_display(item, value):
            display, record = bounded_display(value)
            stored = None
            if streamed and accumulator.matches(value):
                stored = _finish(accumulator)
            else:
                identity = item.get("id", item.get("itemId"))
                if store is not None and identity is not None:
                    stored = store(str(identity), value)
                if accumulator is not None:
                    # A stored complete value supersedes the stream; otherwise the stream is kept.
                    accumulator.abandon(keep=stored is None)
            if stored is not None:
                mark_stored(record, *stored)
            else:
                # Only a copy with exactly this content may later be recorded as the stored output.
                record["contentSha256"] = text_digest(value)[1].hex()
            retained = {**retained, field: display, RETENTION_FIELD: record}
        elif isinstance(value, str) and streamed:
            # The final value fits the display but differs from the longer stream.
            streamed_characters = accumulator.total
            stored = _finish(accumulator)
            if stored is not None:
                record = mark_stored(retention_record(len(value), len(value), 0, None), *stored)
                record["storedCharacters"] = streamed_characters
                retained = {**retained, RETENTION_FIELD: record}
        elif accumulator is not None:
            accumulator.abandon()
        accumulator = None
    return retained


def finished_display(accumulator: OutputAccumulator) -> tuple[str, dict | None]:
    """Publish an accumulator's complete output file and return its final display and record."""
    stored = _finish(accumulator)
    display, record = accumulator.render()
    if record is not None and stored is not None:
        mark_stored(record, *stored)
    return display, record


def _finish(accumulator: OutputAccumulator) -> tuple[int, str] | None:
    try:
        return accumulator.finish()
    except OSError:
        accumulator.abandon()
        return None


def retain_turn(turn, store: Callable[[str, str, str], int | None] | None = None):
    """Return ``turn`` with every item retained; unchanged turns are returned as is.

    ``store(turn_id, item_id, text)`` writes a complete output and returns its byte size and SHA-256.
    """
    if not isinstance(turn, dict) or not isinstance(turn.get("items"), list):
        return turn
    items = turn["items"]
    turn_id = str(turn.get("id") or "")
    bound = (lambda item_id, text: store(turn_id, item_id, text)) if store is not None else None
    retained = [retain_item(item, bound) for item in items]
    if all(new is old for new, old in zip(retained, items)):
        return turn
    return {**turn, "items": retained}


def oversized(turn) -> bool:
    """Whether a turn carries an output field longer than the retained display."""
    if not isinstance(turn, dict):
        return False
    for item in turn.get("items") or ():
        if isinstance(item, dict):
            for field in RETAINED_FIELDS:
                value = item.get(field)
                if isinstance(value, str) and len(value) > RETAINED_CHARACTERS and not is_display(item, value):
                    return True
    return False
