"""Filesystem lifetimes for SQLite-indexed transcript generations.

Negative generations name immutable running snapshots. Their compact and full
representations are identical. Generation zero is the original append log.
Positive generations contain compacted records. Directory leases work across
processes and are released by the kernel after a crash.
"""
from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import struct
import sys


def unreferenced_blocks(ranges, block_size):
    """Yield complete filesystem blocks between sorted full-record ranges."""
    end = 0
    for offset, length in ranges:
        start = (end + block_size - 1) // block_size * block_size
        stop = offset // block_size * block_size
        if stop > start:
            yield start, stop - start
        end = max(end, offset + length)


def minimum_allocation(rows, block_size):
    """Physical lower bound for a sparse full file and a packed compact file."""
    ranges = [(r["full_offset"], r["full_length"]) for r in rows]
    full_size = max(offset + length for offset, length in ranges)
    compact_size = sum(r["compact_length"] for r in rows)
    rounded = sum((size + block_size - 1) // block_size * block_size for size in (full_size, compact_size))
    return rounded - sum(length for _, length in unreferenced_blocks(ranges, block_size))


def has_releasable_gap(path, rows, block_size):
    # A packed, immutable generation with every compact byte referenced has
    # no stale records. Its filesystem bill can still include extent metadata.
    # Copy it again only when the Darwin writer can actually deallocate a gap.
    if sys.platform != "darwin":
        return False
    ranges = ((r["full_offset"], r["full_length"]) for r in rows)
    with path.open("rb") as source:
        for offset, length in unreferenced_blocks(ranges, block_size):
            try:
                data = os.lseek(source.fileno(), offset, os.SEEK_DATA)
            except OSError as error:
                if error.errno in {errno.ENXIO, errno.ENOTSUP, errno.EINVAL}:
                    return False
                raise
            if data < offset + length:
                return True
    return False


def release_sparse_blocks(stream, ranges, block_size):
    # APFS may allocate gaps even when writes are separated by a seek. Deallocate
    # only whole blocks of the unpublished generation, after buffered writes.
    if sys.platform != "darwin":
        return
    stream.flush()
    for offset, length in unreferenced_blocks(ranges, block_size):
        try:
            # Darwin sys/fcntl.h: F_PUNCHHOLE receives a zero-flag fpunchhole_t.
            fcntl.fcntl(stream.fileno(), 99, struct.pack("=IIqq", 0, 0, offset, length))
        except OSError as error:
            if error.errno in {errno.ENOTSUP, errno.ENOTTY, errno.ENOSYS}:
                return
            raise


def record_path(directory: Path, kind: str, generation: int) -> Path:
    if generation < 0:
        return directory / f"in_progress.{-generation}.json"
    suffix = f".{generation}" if generation else ""
    return directory / f"turns.{kind}{suffix}.jsonl"


class DirectoryLease:
    def __init__(self, directory: Path, *, exclusive=False):
        self.fd = os.open(directory, os.O_RDONLY)
        try:
            mode = fcntl.LOCK_EX | fcntl.LOCK_NB if exclusive else fcntl.LOCK_SH
            fcntl.flock(self.fd, mode)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __del__(self):
        if getattr(self, "fd", -1) >= 0:
            self.close()


@contextmanager
def reading_directory(directory: Path):
    # A reader beginning before the first save still needs a consistent view if
    # the directory appears between this check and its SELECT.
    try:
        lease = DirectoryLease(directory)
    except FileNotFoundError:
        yield False
    else:
        try:
            yield True
        finally:
            lease.close()


def new_generation() -> int:
    return secrets.randbelow(2**63 - 1) + 1


def metadata_path(directory, generation):
    return directory / (f"meta.{-generation}.json" if generation else "meta.json")


def write_snapshot(directory: Path, data: bytes, *, metadata=False) -> int:
    generation = -new_generation()
    path = metadata_path(directory, generation) if metadata else record_path(directory, "full", generation)
    temporary = path.with_suffix(".json.tmp")
    with open(temporary, "xb", opener=private_file) as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    # Never overwrite an existing generation, even on identifier collision.
    os.link(temporary, path)
    temporary.unlink()
    return generation


def private_file(path, flags):
    return os.open(path, flags, 0o600)


def ensure_identity(directory, thread_id):
    # A hashed directory cannot be reversed by a sweep after a first save
    # fails. Install its identity before creating any snapshot or append log.
    if "~" not in directory.name or (directory / "identity.json").is_file():
        return
    candidate = directory / f"identity.{new_generation()}.tmp"
    try:
        with open(candidate, "xb", opener=private_file) as output:
            output.write(json.dumps(thread_id).encode())
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(candidate, directory / "identity.json")
        except FileExistsError:
            pass
        sync_directory(directory)
    finally:
        candidate.unlink(missing_ok=True)


def ensure_directory(directory):
    if directory.is_dir():
        return
    ensure_directory(directory.parent)
    directory.mkdir(mode=0o700, exist_ok=True)
    sync_directory(directory.parent)


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def generation_files(directory):
    """Only names owned by the offset index, excluding live/output journals."""
    for path in directory.iterdir():
        slot = re.fullmatch(r"(?:in_progress|meta)\.([1-9][0-9]*)\.json(\.tmp)?", path.name)
        if slot:
            yield path, None if slot[2] else -int(slot[1])
            continue
        log = re.fullmatch(r"turns\.(?:full|compact)(?:\.([1-9][0-9]*))?\.jsonl", path.name)
        if log:
            yield path, int(log[1] or 0)
