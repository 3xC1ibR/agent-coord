"""Lossless compression of idle transcript record files, read in place.

A transcript generation (``turns.full*.jsonl`` and ``turns.compact*.jsonl``) is
read by byte offset: SQLite names the offset and length of each record. A file
compressed with one stream could not be read that way, so the compressed form
is a sequence of independent chunks with an index:

    header   8-byte magic, u32 version, u32 chunk size
    chunks   zlib streams, each the compression of ``chunk size`` logical bytes
    index    per chunk: u64 offset and u32 length of its stream in the file;
             a length of zero is a chunk of zero bytes (a sparse hole)
    trailer  u64 index offset, u64 logical size, u32 chunk count,
             u32 CRC-32 of the index, 8-byte end magic

The file keeps its name and modification time, and every offset in the SQLite
index keeps addressing the logical bytes, so listing, linking and removal are
unchanged. Its size on disk is that of the container: the logical size is
``open_reader(path).size``, and code must not take it from ``stat``. A reader never
sees a difference: ``open_reader`` returns an object with ``pread`` for both
forms and ``open_stream`` returns an ordinary seekable binary file. The
standard library has no random-access zstd before Python 3.14, so zlib is used.

A compressed file is read only (mode 0400): code that still opens it for
appending fails instead of writing records into the container. A writer calls
``ensure_plain`` first, which restores the plain file, and a later retention
run compresses it again after it stayed idle.

Compression runs while the caller holds the thread directory's exclusive lease
(``transcript_generations.DirectoryLease``): that excludes every writer and every
reader that takes the shared lease. A reader that opens the file by name
without a lease sees either file, and both read the same bytes.
"""
from __future__ import annotations

import collections
import errno
import fcntl
import io
import os
from pathlib import Path
import secrets
import struct
import zlib

MAGIC = b"RFZCHNK1"
END_MAGIC = b"RFZCEND1"
VERSION = 1
CHUNK_SIZE = 256 * 1024
COMPRESSION_LEVEL = 6
_HEADER = struct.Struct("<8sII")
_ENTRY = struct.Struct("<QI")
_TRAILER = struct.Struct("<QQII8s")
_SEEK_DATA = getattr(os, "SEEK_DATA", None)
_CACHED_CHUNKS = 8
SUFFIX = ".compressing"


class CorruptCompressedFile(OSError):
    """The container is truncated, altered or not a container."""

    def __init__(self, path, reason: str) -> None:
        super().__init__(errno.EIO, f"Corrupt compressed transcript file ({reason})", os.fspath(path))


def _read_exact(fd: int, length: int, offset: int) -> bytes:
    parts = []
    while length > 0:
        piece = os.pread(fd, length, offset)
        if not piece:
            break
        parts.append(piece)
        length -= len(piece)
        offset += len(piece)
    return parts[0] if len(parts) == 1 else b"".join(parts)


def _fd_is_compressed(fd: int) -> bool:
    """Whether a freshly opened descriptor is a container. Moves its offset; every later read is positional."""
    return os.read(fd, len(MAGIC)) == MAGIC


def is_compressed(path) -> bool:
    """True when ``path`` is a compressed container. A missing file is not one."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        return _fd_is_compressed(fd)
    finally:
        os.close(fd)


class PlainReader:
    """Positional reads of an ordinary file."""

    compressed = False

    def __init__(self, fd: int, path) -> None:
        self._fd = fd
        self.path = os.fspath(path)
        self.size = os.fstat(fd).st_size

    def pread(self, length: int, offset: int) -> bytes:
        return _read_exact(self._fd, length, offset)

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class CompressedReader(PlainReader):
    """Positional reads of the logical bytes of a container."""

    compressed = True

    def __init__(self, fd: int, path) -> None:
        self._fd = fd
        self.path = os.fspath(path)
        try:
            self._parse()
        except BaseException:
            os.close(fd)
            self._fd = -1
            raise
        self._cache: collections.OrderedDict[int, bytes] = collections.OrderedDict()

    def _parse(self) -> None:
        physical = os.fstat(self._fd).st_size
        if physical < _HEADER.size + _TRAILER.size:
            raise CorruptCompressedFile(self.path, "too short")
        magic, version, chunk_size = _HEADER.unpack(_read_exact(self._fd, _HEADER.size, 0))
        if magic != MAGIC or version != VERSION or chunk_size <= 0:
            raise CorruptCompressedFile(self.path, "unknown header")
        index_offset, size, count, index_crc, end = _TRAILER.unpack(
            _read_exact(self._fd, _TRAILER.size, physical - _TRAILER.size))
        if end != END_MAGIC:
            raise CorruptCompressedFile(self.path, "missing trailer")
        if count != -(-size // chunk_size) or index_offset + count * _ENTRY.size != physical - _TRAILER.size:
            raise CorruptCompressedFile(self.path, "inconsistent index")
        raw = _read_exact(self._fd, count * _ENTRY.size, index_offset)
        if len(raw) != count * _ENTRY.size or zlib.crc32(raw) != index_crc:
            raise CorruptCompressedFile(self.path, "index checksum")
        self.size = size
        self.chunk_size = chunk_size
        self._index = raw  # Unpacked on demand: a sparse generation has tens of thousands of chunks.
        self.chunk_count = count
        self._data_end = index_offset

    def _chunk(self, number: int) -> bytes:
        cached = self._cache.get(number)
        if cached is not None:
            self._cache.move_to_end(number)
            return cached
        offset, length = _ENTRY.unpack_from(self._index, number * _ENTRY.size)
        expected = min(self.chunk_size, self.size - number * self.chunk_size)
        if length == 0:
            data = bytes(expected)
        else:
            if offset < _HEADER.size or offset + length > self._data_end:
                raise CorruptCompressedFile(self.path, "chunk outside the file")
            try:
                data = zlib.decompress(_read_exact(self._fd, length, offset))
            except zlib.error as error:
                raise CorruptCompressedFile(self.path, f"chunk {number}: {error}") from error
            if len(data) != expected:
                raise CorruptCompressedFile(self.path, f"chunk {number} has the wrong length")
        self._cache[number] = data
        if len(self._cache) > _CACHED_CHUNKS:
            self._cache.popitem(last=False)
        return data

    def pread(self, length: int, offset: int) -> bytes:
        end = min(offset + length, self.size)
        if length <= 0 or offset < 0 or offset >= end:
            return b""
        size = self.chunk_size
        first, last = offset // size, (end - 1) // size
        if first == last:
            return self._chunk(first)[offset - first * size:end - first * size]
        parts = []
        for number in range(first, last + 1):
            start = number * size
            parts.append(self._chunk(number)[max(offset, start) - start:min(end, start + size) - start])
        return b"".join(parts)


def open_reader(path) -> PlainReader:
    """Open a record file for positional reads, plain or compressed, through one descriptor."""
    fd = os.open(path, os.O_RDONLY)
    try:
        if _fd_is_compressed(fd):
            return CompressedReader(fd, path)
        return PlainReader(fd, path)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def read_range(path, offset: int, length: int) -> bytes:
    """The ``length`` bytes at ``offset`` of a plain or compressed file."""
    with open_reader(path) as source:
        return source.pread(length, offset)


class _Stream(io.RawIOBase):
    def __init__(self, reader: PlainReader) -> None:
        super().__init__()
        self._reader = reader
        self._position = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        base = {os.SEEK_SET: 0, os.SEEK_CUR: self._position, os.SEEK_END: self._reader.size}[whence]
        if base + offset < 0:
            raise OSError(errno.EINVAL, "Negative seek position")
        self._position = base + offset
        return self._position

    def readinto(self, buffer) -> int:
        data = self._reader.pread(len(buffer), self._position)
        buffer[:len(data)] = data
        self._position += len(data)
        return len(data)

    def close(self) -> None:
        if not self.closed:
            self._reader.close()
        super().close()


def open_stream(path) -> io.BufferedReader:
    """Open a plain or compressed file as an ordinary seekable binary file."""
    return io.BufferedReader(_Stream(open_reader(path)), buffer_size=CHUNK_SIZE)


def read_bytes(path) -> bytes:
    with open_reader(path) as source:
        return source.pread(source.size, 0)


# -- Writing ---------------------------------------------------------------------------------


class Skipped(Exception):
    """The file was left as it was; ``args[0]`` says why."""


def _has_data(fd: int, start: int, stop: int) -> bool:
    if _SEEK_DATA is None:
        return True
    try:
        return os.lseek(fd, start, _SEEK_DATA) < stop
    except OSError as error:
        if error.errno == errno.ENXIO:
            return False
        return True  # The filesystem cannot say; read the bytes.


def _identity(status) -> tuple:
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns


def _sync_directory(directory) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _staging_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.{secrets.token_hex(6)}{SUFFIX}")


def remove_abandoned_staging(directory, *, older_than: float) -> int:
    """Remove ``*.compressing`` files a crashed run left; those newer than ``older_than`` stay."""
    removed = 0
    for path in Path(directory).glob(f"*{SUFFIX}"):
        try:
            if path.stat().st_mtime < older_than:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def compress_file(path, *, level: int = COMPRESSION_LEVEL, chunk_size: int = CHUNK_SIZE) -> dict:
    """Replace ``path`` by its compressed form, preserving its modification time.

    The caller holds the thread directory's exclusive lease. Returns the logical
    size and the allocated bytes before and after. Raises ``Skipped`` and leaves
    the file as it was when it is already compressed, is being written, changed
    while it was read, or would not use fewer blocks.
    """
    path = Path(path)
    fd = os.open(path, os.O_RDONLY)
    staged = None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Skipped("the file is being written") from None
        before = os.fstat(fd)
        if _fd_is_compressed(fd):
            raise Skipped("already compressed")
        size = before.st_size
        if size == 0:
            raise Skipped("empty")
        staged = _staging_path(path)
        entries = []
        with open(staged, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
            output.write(_HEADER.pack(MAGIC, VERSION, chunk_size))
            for start in range(0, size, chunk_size):
                length = min(chunk_size, size - start)
                if not _has_data(fd, start, start + length):
                    entries.append((0, 0))
                    continue
                chunk = _read_exact(fd, length, start)
                if len(chunk) != length:
                    raise Skipped("the file shrank while it was read")
                if chunk.count(0) == length:
                    entries.append((0, 0))
                    continue
                packed = zlib.compress(chunk, level)
                if zlib.decompress(packed) != chunk:
                    raise OSError(errno.EIO, "A compressed chunk did not round-trip", os.fspath(path))
                entries.append((output.tell(), len(packed)))
                output.write(packed)
            index = b"".join(_ENTRY.pack(*entry) for entry in entries)
            index_offset = output.tell()
            output.write(index)
            output.write(_TRAILER.pack(index_offset, size, len(entries), zlib.crc32(index), END_MAGIC))
            output.flush()
            os.fsync(output.fileno())
        after_read = os.fstat(fd)
        if _identity(after_read) != _identity(before) or _identity(os.stat(path)) != _identity(before):
            raise Skipped("the file changed while it was read")
        staged_status = os.stat(staged)
        block = staged_status.st_blksize or 4096
        if staged_status.st_blocks * 512 + block > before.st_blocks * 512:
            raise Skipped("compression would not free a block")
        with open_reader(staged) as check:  # The container must parse and report the same size.
            if check.size != size:
                raise OSError(errno.EIO, "The compressed file has the wrong size", os.fspath(staged))
        os.utime(staged, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.chmod(staged, 0o400)
        os.replace(staged, path)
        staged = None
        _sync_directory(path.parent)
        return {"logical_bytes": size, "allocated_before": before.st_blocks * 512,
                "allocated_after": staged_status.st_blocks * 512}
    finally:
        os.close(fd)
        if staged is not None:
            staged.unlink(missing_ok=True)


def decompress_file(path) -> bool:
    """Restore ``path`` to a plain file, preserving its modification time.

    Safe against concurrent callers and against readers holding the old file.
    Returns False when the file was already plain.
    """
    path = Path(path)
    while True:
        try:
            fd = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            return False
        staged = None
        try:
            if not _fd_is_compressed(fd):
                return False
            fcntl.flock(fd, fcntl.LOCK_EX)  # Another writer restoring it finishes first.
            current = os.stat(path)
            held = os.fstat(fd)
            if (current.st_dev, current.st_ino) != (held.st_dev, held.st_ino):
                continue  # Replaced while waiting: look again.
            reader = CompressedReader(os.dup(fd), path)
            staged = _staging_path(path)
            with reader, open(staged, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
                size = reader.size
                for number in range(reader.chunk_count):
                    if _ENTRY.unpack_from(reader._index, number * _ENTRY.size)[1] == 0:
                        output.seek(min(size, (number + 1) * reader.chunk_size))
                        continue
                    output.write(reader._chunk(number))
                output.truncate(size)
                output.flush()
                os.fsync(output.fileno())
            os.utime(staged, ns=(held.st_atime_ns, held.st_mtime_ns))
            os.replace(staged, path)
            staged = None
            _sync_directory(path.parent)
            return True
        finally:
            os.close(fd)
            if staged is not None:
                staged.unlink(missing_ok=True)


def ensure_plain(path) -> bool:
    """Make ``path`` appendable. A writer calls this before opening a record file for appending."""
    return decompress_file(path)
