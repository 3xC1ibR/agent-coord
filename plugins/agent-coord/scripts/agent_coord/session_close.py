"""Stop a terminal Codex only when its open transcript identifies the process.

A terminal Claude Code is never signalled; its thread closes only after the
process is proven gone.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .store import CoordinationError

try:  # Python 3.14+; older runtimes decode with the zstd executable.
    from compression import zstd as _zstd
except ImportError:  # pragma: no cover - depends on the interpreter version
    _zstd = None

# Codex 0.172+ compresses idle rollouts to `.jsonl.zst` and restores a plain
# `.jsonl` before resuming one, so a live writer always appends to plain JSONL.
_PLAIN_ROLLOUT = ".jsonl"
_COMPRESSED_ROLLOUT = ".jsonl.zst"
_ZSTD_EXECUTABLES = ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd")
_METADATA_LINE_LIMIT = 16 * 1024 * 1024
# A corrupt or truncated archive fails closed like an unreadable plain rollout.
_METADATA_ERRORS = (OSError, ValueError, EOFError) + ((_zstd.ZstdError,) if _zstd is not None else ())
_DECOMPRESSION_TIMEOUT_SECONDS = 5


def _zstd_executable() -> str | None:
    return shutil.which("zstd") or next(
        (candidate for candidate in _ZSTD_EXECUTABLES if os.access(candidate, os.X_OK)), None)


def _first_compressed_line(path: Path) -> str:
    """Decode only the leading record; rollouts can expand to hundreds of MB."""
    if _zstd is not None:
        with _zstd.open(path, "rt", encoding="utf-8") as stream:
            return stream.readline(_METADATA_LINE_LIMIT)
    executable = _zstd_executable()
    if executable is None:
        raise OSError("zstd is unavailable")
    process = subprocess.Popen([executable, "--decompress", "--stdout", "--quiet", "--", str(path)],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    timer = threading.Timer(_DECOMPRESSION_TIMEOUT_SECONDS, process.kill)
    timer.start()
    try:
        line = process.stdout.readline(_METADATA_LINE_LIMIT)
    finally:
        timer.cancel()
        # Closing the pipe ends a decoder with output left (SIGPIPE is restored
        # in the child); a forced kill is only for one that still lingers.
        process.stdout.close()
        try:
            process.wait(timeout=_DECOMPRESSION_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    return line.decode("utf-8")


def _first_line(path: Path) -> str:
    if path.name.endswith(_COMPRESSED_ROLLOUT):
        return _first_compressed_line(path)
    with path.open(encoding="utf-8") as stream:
        return stream.readline()


def _command(arguments: list[str]) -> str:
    try:
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CoordinationError("Cannot verify the terminal session. Exit it in its terminal, then close this thread.") from exc
    if result.returncode not in {0, 1} or (result.returncode and result.stderr.strip()):
        raise CoordinationError("Cannot verify the terminal session. Exit it in its terminal, then close this thread.")
    return result.stdout


def _owners(transcript: Path) -> set[int]:
    return {int(line[1:]) for line in _command(["lsof", "-nP", "-Fp", str(transcript)]).splitlines()
            if line.startswith("p") and line[1:].isdigit()}


def _is_terminal_codex(pid: int) -> bool:
    try:
        command = shlex.split(_command(["ps", "-ww", "-p", str(pid), "-o", "args="]).strip())
    except ValueError:
        return False
    tty = _command(["ps", "-p", str(pid), "-o", "tty="]).strip()
    return bool(command and Path(command[0]).name == "codex" and tty and tty not in {"?", "??"}
                and not {"app-server", "exec", "exec-server", "review"}.intersection(command[1:]))


ROLLOUT_MISSING = "no rollout found for thread id"


def rollout_is_archived(thread_id) -> bool:
    """Whether Codex holds this thread's rollout under ``archived_sessions/``.

    Codex archives a thread by moving its rollout there. A request that then
    looks for the rollout among the open sessions reports that none exists.
    """
    try:
        identity = str(uuid.UUID(thread_id))
    except (ValueError, TypeError, AttributeError):
        return False
    root = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "archived_sessions"
    try:
        return any(next(root.glob(f"**/*-{identity}{suffix}"), None) is not None
                   for suffix in (_PLAIN_ROLLOUT, _COMPRESSED_ROLLOUT))
    except OSError:
        return False


def archived_rollout_reported_missing(error: BaseException, thread_id) -> bool:
    """A Codex failure that names no rollout although the archived one exists."""
    return ROLLOUT_MISSING in str(error).lower() and rollout_is_archived(thread_id)


ARCHIVE_TIMEOUT = "did not respond to thread/archive"
# Linux stamps inode times from a coarse kernel clock that can trail
# ``time.time()`` by one scheduler tick (up to 10 ms), so a rename made just
# after a request can carry a status-change time slightly before it. This
# allowance covers that lag only; filesystems with one-second timestamps
# still fail closed.
TIMESTAMP_GRANULARITY_SECONDS = 0.1


def _rollout_paths(thread_id, folder: str) -> list[Path] | None:
    """Every rollout file for one native identity under one Codex folder."""
    try:
        identity = str(uuid.UUID(thread_id))
    except (ValueError, TypeError, AttributeError):
        return None
    root = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / folder
    try:
        return [path for suffix in (_PLAIN_ROLLOUT, _COMPRESSED_ROLLOUT)
                for path in root.glob(f"**/*-{identity}{suffix}")]
    except OSError:
        return None


def archived_rollout_after_archive_timeout(error: BaseException, thread_id, *, since: float) -> bool:
    """Whether a timed-out archive request in fact archived the exact rollout.

    The archived rollout is the receipt the missing response would have
    carried only when it is fresh native evidence for this request: exactly
    one archived rollout whose validated session metadata names this thread,
    no rollout still held open under ``sessions/``, a status-change time at
    or after ``since`` within the kernel timestamp granularity (a rename into
    ``archived_sessions/`` updates it, while a stale preexisting archive keeps
    its older one), and an unchanged file
    fingerprint across the metadata read. Anything stale, ambiguous or
    unverified returns ``False`` so the caller keeps the original timeout.
    """
    if ARCHIVE_TIMEOUT not in str(error).lower():
        return False
    archived = _rollout_paths(thread_id, "archived_sessions")
    open_copies = _rollout_paths(thread_id, "sessions")
    if archived is None or open_copies is None or len(archived) != 1 or open_copies:
        return False
    path = archived[0]
    try:
        identity = str(uuid.UUID(thread_id))
        before = path.stat()
        if before.st_ctime < since - TIMESTAMP_GRANULARITY_SECONDS:
            return False
        metadata = json.loads(_first_line(path))
        if (not isinstance(metadata, dict) or metadata.get("type") != "session_meta"
                or not isinstance(metadata.get("payload"), dict)
                or metadata["payload"].get("id") != identity):
            return False
        after = path.stat()
    except (CoordinationError,) + _METADATA_ERRORS:
        return False
    return (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (
        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)


def _transcript(session: dict) -> tuple[Path, dict]:
    error = "Cannot safely stop this session from the UI. Exit it in its terminal, then close this thread."
    if session["client"] != "codex":
        raise CoordinationError(error)
    try:
        session_id = str(uuid.UUID(session["session_id"]))
    except (ValueError, TypeError) as exc:
        raise CoordinationError(error) from exc
    root = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))

    def matches(suffix: str) -> list[Path]:
        return [path for folder in ("sessions", "archived_sessions")
                for path in (root / folder).glob(f"**/*-{session_id}{suffix}")]

    # A plain rollout is the one a live writer holds, including while Codex
    # compresses or restores it, so it takes precedence over a compressed copy.
    transcripts = matches(_PLAIN_ROLLOUT) or matches(_COMPRESSED_ROLLOUT)
    if len(transcripts) != 1:
        raise CoordinationError(error)
    transcript = transcripts[0]
    try:
        metadata = json.loads(_first_line(transcript))
        if (not isinstance(metadata, dict) or metadata.get("type") != "session_meta"
                or not isinstance(metadata.get("payload"), dict) or metadata["payload"].get("id") != session_id):
            raise CoordinationError(error)
    except _METADATA_ERRORS as exc:
        raise CoordinationError(error) from exc
    return transcript, metadata["payload"]


def is_external_codex_session(session: dict) -> bool:
    """Recognize desktop/IDE conversations from their own validated metadata.

    Codex records these as `vscode`, including imported terminal conversations.
    This is a transport classification, not proof of where a thread began.
    Missing or unknown metadata retains the terminal
    ownership guard rather than assuming that closure is safe.
    """
    try:
        _, metadata = _transcript(session)
    except CoordinationError:
        return False
    return metadata.get("source") == "vscode"


def _is_owned_provider(pid: int, transport_pid: int) -> bool:
    """Recognize the native app-server child of an owned launcher (e.g. npm)."""
    if pid == transport_pid:
        return True
    try:
        command = shlex.split(_command(["ps", "-ww", "-p", str(pid), "-o", "args="]).strip())
        if len(command) < 2 or Path(command[0]).name != "codex" or command[1] != "app-server":
            return False
        parent = _command(["ps", "-p", str(pid), "-o", "ppid="]).strip()
        return parent.isdigit() and int(parent) == transport_pid
    except (ValueError, CoordinationError):
        return False


def verify_terminal_handoff(session: dict, *, minimum_idle_seconds: float = 180,
                            permitted_owner: int | None = None) -> None:
    """Verify an orphaned registration without signalling any provider.

    A quiet heartbeat alone cannot release an idle terminal. Its exact native
    transcript must also be quiet and have no other open owner. After resume,
    only our newly attached provider or its native launcher child may hold it open.

    A recorded active turn blocks release unless only a compressed rollout
    exists: Codex compresses a rollout only after seven unmodified days while
    holding its writer lock, and restores plain JSONL before any later write,
    so that turn ended without reporting completion.
    """
    error = "This conversation still has an external owner or recent activity. Exit it there before continuing in Ribbon Field."
    if session["presence"] != "stale":
        raise CoordinationError(error)
    transcript, _ = _transcript(session)
    if session.get("turn_active") and not transcript.name.endswith(_COMPRESSED_ROLLOUT):
        raise CoordinationError(error)
    try:
        before = transcript.stat()
        if permitted_owner is None and time.time() - before.st_mtime < minimum_idle_seconds:
            raise CoordinationError(error)
        for _ in range(2):
            if any(permitted_owner is None or not _is_owned_provider(pid, permitted_owner)
                   for pid in _owners(transcript)):
                raise CoordinationError(error)
        after = transcript.stat()
    except OSError as exc:
        raise CoordinationError("Cannot verify the saved conversation. Retry after its terminal exits.") from exc
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise CoordinationError(error)


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))


def _process_start(pid: int) -> str:
    """Return the process start time as Claude Code records it (UTC `lstart`)."""
    return " ".join(_command(["env", "TZ=UTC", "ps", "-p", str(pid), "-o", "lstart="]).split())


def _process_arguments() -> dict[int, str]:
    processes = {}
    for line in _command(["ps", "-ax", "-ww", "-o", "pid=,args="]).splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) == 2 and fields[0].isdigit():
            processes[int(fields[0])] = fields[1]
    return processes


def _is_claude_command(arguments: str) -> bool:
    words = arguments.split()[:2]
    return bool(words) and (Path(words[0]).name == "claude" or any(
        "claude-code" in word and word.endswith("cli.js") for word in words))


def _claude_process_alive(pid: int, recorded_start) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    if not isinstance(recorded_start, str) or not recorded_start.strip():
        return True  # Without a recorded start, PID reuse cannot be excluded.
    started = _process_start(pid)
    # An empty start means the process exited; a different one is a reused PID.
    return bool(started) and started == " ".join(recorded_start.split())


def _live_claude_owners(session_id: str) -> set[int]:
    """Find any live Claude Code process attached to this conversation.

    Claude Code does not hold its transcript open, so the open-file proof used
    for Codex is unavailable. Claude Code registers each running process in
    `<config>/sessions/<pid>.json` with its current session and start time; a
    process started with the session in its arguments also counts as live.
    """
    error = "Cannot safely stop this session from the UI. Exit it in its terminal, then close this thread."
    registry = _claude_home() / "sessions"
    if not registry.is_dir():
        raise CoordinationError(error)  # Absence of a live process cannot be proven.
    owners = set()
    for path in registry.glob("*.json"):
        if not path.stem.isdigit():
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = None  # Unknown (e.g. partially written): live means unsafe.
        if isinstance(record, dict) and record.get("sessionId") != session_id:
            continue
        pid = int(path.stem)
        if _claude_process_alive(pid, record.get("procStart") if isinstance(record, dict) else None):
            owners.add(pid)
    owners.update(pid for pid, arguments in _process_arguments().items()
                  if pid != os.getpid() and session_id in arguments and _is_claude_command(arguments))
    return owners


def verify_claude_orphan(session: dict, *, minimum_idle_seconds: float = 180) -> None:
    """Prove that no Claude Code process still owns a terminal conversation.

    The registration must be stale, no live registered or session-specific
    Claude process may exist, and any transcript must be quiet and unchanged
    across two process checks. A recorded active turn does not block release:
    once its process is gone, that turn ended without reporting completion.
    """
    error = "Cannot safely stop this session from the UI. Exit it in its terminal, then close this thread."
    if session["presence"] != "stale":
        raise CoordinationError(error)
    try:
        session_id = str(uuid.UUID(session["session_id"]))
    except (ValueError, TypeError) as exc:
        raise CoordinationError(error) from exc
    # Claude Code removes old transcripts on its own retention schedule, so a
    # missing transcript is not evidence of live work.
    transcripts = list((_claude_home() / "projects").glob(f"*/{session_id}.jsonl"))
    if len(transcripts) > 1:
        raise CoordinationError(error)

    def fingerprint():
        if not transcripts:
            return None
        status = transcripts[0].stat()
        return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns

    try:
        before = fingerprint()
        if before is not None and time.time() - before[3] / 1e9 < minimum_idle_seconds:
            raise CoordinationError(error)
        for _ in range(2):
            if _live_claude_owners(session_id):
                raise CoordinationError(error)
        after = fingerprint()
    except OSError as exc:
        raise CoordinationError("Cannot verify the saved conversation. Retry after its terminal exits.") from exc
    if before != after:
        raise CoordinationError(error)


def stop_terminal_session(session: dict, *, timeout: float = 5) -> None:
    """Never signal a shared app-server, shell, or a remembered/reused pane ID."""
    if session["presence"] == "offline":
        return
    if session["client"] == "claude":
        # Only release an orphaned registration; a live Claude is never signalled.
        verify_claude_orphan(session)
        return
    error = "Cannot safely stop this session from the UI. Exit it in its terminal, then close this thread."
    transcript, _ = _transcript(session)
    owners = _owners(transcript)
    if not owners:
        # An exited terminal or archived app subagent can miss SessionEnd.
        # Reuse the handoff proof: stale, inactive, quiet, and still unowned.
        verify_terminal_handoff(session)
        return
    if len(owners) != 1:
        raise CoordinationError(error)
    pid = next(iter(owners))
    if pid == os.getpid() or not _is_terminal_codex(pid) or _owners(transcript) != {pid}:
        raise CoordinationError(error)
    try:
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            os.kill(pid, 0)
            time.sleep(0.05)
    except ProcessLookupError:
        return
    except OSError as exc:
        raise CoordinationError(f"Could not stop the terminal session: {exc}") from exc
    raise CoordinationError("The terminal session has not exited yet. Retry Close after it exits.")
