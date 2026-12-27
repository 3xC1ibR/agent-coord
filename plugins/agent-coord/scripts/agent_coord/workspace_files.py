"""Read-only workspace files for native and future remote clients.

Paths in the protocol are relative, slash-separated names; only the server
interprets its filesystem paths. Authentication belongs to the HTTP boundary.
This is a browsing boundary, not a sandbox for code running as the same user.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path, PurePosixPath
import stat

from .store import CoordinationError

MAX_ENTRIES = 5000
MAX_PREVIEW_BYTES = 128 * 1024
SEARCH_RESULTS = 12
# Directories whose contents are dependencies, build products or archives. They
# are pruned at any depth, by ripgrep and by the fallback walk alike.
PRUNED_DIRECTORIES = ("node_modules", "vendor", "build", "dist", "__pycache__", "3rd-party", "out",
                      "venv", ".venv", ".archive", ".dormant")
RIPGREP_SECONDS = 2.0
RIPGREP_BYTES = 8 * 1024 * 1024
FALLBACK_SECONDS = 1.0
FALLBACK_NAMES = 20000
# Completion sends one search per keystroke; one inventory serves the burst.
INVENTORY_SECONDS = 15.0
INVENTORY_REFRESH_SECONDS = 2.0
INVENTORY_ROOTS = 4

# An absent ripgrep is looked for again after this long; one may be installed meanwhile.
RIPGREP_ABSENT_SECONDS = 60.0

_ripgrep_lock = threading.Lock()
_ripgrep_path: str | None = None
_ripgrep_resolved_at: float | None = None
_inventory_lock = threading.Lock()
_inventories: OrderedDict[str, tuple[float, list[str], bool]] = OrderedDict()
_inventory_builds: dict[str, threading.Lock] = {}


class FolderUnavailableError(CoordinationError):
    """A directory listing can be retried after the folder is restored or made readable."""


def _is_directory(root: str) -> bool:
    try:
        return os.path.isabs(root) and os.path.isdir(root)
    except (OSError, ValueError):
        return False


def _ripgrep_candidates():
    """Installed ripgrep first, then the copies bundled with the agent clients."""
    found = shutil.which("rg")
    if found:
        yield found
    yield from ("/opt/homebrew/bin/rg", "/usr/local/bin/rg", "/usr/bin/rg")
    home = Path.home()

    def newest(pattern, base=home):
        try:
            paths = [path for path in base.glob(pattern) if path.is_file()]
            return sorted(paths, key=lambda path: path.stat().st_mtime, reverse=True)
        except OSError:
            return []
    for pattern in (".codex/packages/app-server-daemon/releases/*/codex-path/rg",
                    ".codex/plugins/.plugin-appserver/codex-cli/codex-path/rg"):
        yield from map(str, newest(pattern))
    for prefix in ("/opt/homebrew/lib/node_modules", "/usr/local/lib/node_modules"):
        yield from map(str, newest("@openai/codex*/vendor/*/path/rg", Path(prefix)))
        yield from map(str, newest("@anthropic-ai/claude-code/vendor/ripgrep/*/rg", Path(prefix)))
    # The Claude Code executable serves as ripgrep when started under that name.
    yield from map(str, newest(".local/share/claude/versions/*"))


def _is_ripgrep(path: str) -> bool:
    try:
        probe = subprocess.run(["rg", "--version"], executable=path, capture_output=True,
                               timeout=RIPGREP_SECONDS, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0 and probe.stdout.startswith(b"ripgrep ")


def ripgrep_path(refresh: bool = False) -> str | None:
    """The ripgrep executable for this process, resolved once and re-resolved when it disappears."""
    global _ripgrep_path, _ripgrep_resolved_at
    with _ripgrep_lock:
        if _ripgrep_resolved_at is not None and not refresh and (
                os.access(_ripgrep_path, os.X_OK) if _ripgrep_path is not None
                else time.monotonic() - _ripgrep_resolved_at < RIPGREP_ABSENT_SECONDS):
            return _ripgrep_path
        seen = set()
        _ripgrep_path = None
        for candidate in _ripgrep_candidates():
            if candidate in seen or not os.access(candidate, os.X_OK):
                continue
            seen.add(candidate)
            if _is_ripgrep(candidate):
                _ripgrep_path = candidate
                break
        _ripgrep_resolved_at = time.monotonic()
        return _ripgrep_path


def clear_inventories() -> None:
    """Forget every cached file inventory."""
    with _inventory_lock:
        _inventories.clear()


def _ripgrep_inventory(root_path: Path) -> list[str] | None:
    """Every file ripgrep lists under the root, or None when ripgrep cannot answer."""
    executable = ripgrep_path()
    if executable is None:
        return None
    command = ["rg", "--files", "--no-require-git"]
    for name in PRUNED_DIRECTORIES:
        command += ["--glob", "!**/" + name + "/**"]
    try:
        process = subprocess.run(command, executable=executable, cwd=root_path, capture_output=True,
                                 timeout=RIPGREP_SECONDS, check=False, stdin=subprocess.DEVNULL)
        # Status 2 with a listing means some directory was unreadable; the
        # readable files are still the answer.
        if (process.returncode not in (0, 1, 2) or process.returncode == 2 and not process.stdout
                or len(process.stdout) > RIPGREP_BYTES):
            return None
        return process.stdout.decode("utf-8").splitlines()
    except OSError:
        ripgrep_path(refresh=True)
        return None
    except (subprocess.SubprocessError, UnicodeError):
        return None


def _walk_inventory(root_path: Path) -> tuple[list[str], bool]:
    """A breadth-first listing bounded in names and time, for hosts without ripgrep."""
    names, pending, deadline = [], deque([""]), time.monotonic() + FALLBACK_SECONDS
    pruned = set(PRUNED_DIRECTORIES)
    while pending:
        if len(names) >= FALLBACK_NAMES or time.monotonic() > deadline:
            return names, True
        relative = pending.popleft()
        try:
            with os.scandir(root_path / relative if relative else root_path) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError:
            continue  # An unreadable or removed directory has nothing to offer.
        for entry in entries:
            if entry.name.startswith("."):
                continue
            path = relative + "/" + entry.name if relative else entry.name
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in pruned:
                        pending.append(path)
                elif entry.is_file(follow_symlinks=False):
                    names.append(path)
            except OSError:
                continue
    return names, False


def _inventory(root_path: Path, *, newer_than: float | None = None) -> tuple[float, list[str], bool]:
    """The root's file names, shared by the searches of one typing burst."""
    key = str(root_path)
    with _inventory_lock:
        now = time.monotonic()
        for stale in [name for name, entry in _inventories.items() if now - entry[0] > 8 * INVENTORY_SECONDS]:
            del _inventories[stale]
        build = _inventory_builds.setdefault(key, threading.Lock())
    with build:
        with _inventory_lock:
            cached = _inventories.get(key)
            if cached and time.monotonic() - cached[0] < INVENTORY_SECONDS and (
                    newer_than is None or cached[0] > newer_than):
                _inventories.move_to_end(key)
                return cached
        names = _ripgrep_inventory(root_path)
        truncated = False
        if names is None:
            names, truncated = _walk_inventory(root_path)
        entry = (time.monotonic(), names, truncated)
        with _inventory_lock:
            _inventories[key] = entry
            _inventories.move_to_end(key)
            while len(_inventories) > INVENTORY_ROOTS:
                _inventories.popitem(last=False)
            _inventory_builds.pop(key, None)
        return entry


def _search(root_path: Path, query: str) -> dict:
    needle = query.casefold()

    def find(names):
        matches = [name for name in names if needle in name.casefold()]
        matches.sort(key=lambda name: (not name.rpartition("/")[2].casefold().startswith(needle),
                                       len(name), name.casefold()))
        return matches
    built, names, truncated = _inventory(root_path)
    matches = find(names)
    if not matches and time.monotonic() - built > INVENTORY_REFRESH_SECONDS:
        # The file may have been created since the inventory was taken.
        built, names, truncated = _inventory(root_path, newer_than=built)
        matches = find(names)
    entries, examined = [], 0
    for name in matches:
        if len(entries) == SEARCH_RESULTS:
            break
        examined += 1
        candidate = root_path / name
        try:
            if candidate.is_symlink() or not candidate.is_file() or not candidate.resolve().is_relative_to(root_path):
                continue
        except OSError:
            continue
        entries.append({"path": name, "root": str(root_path), "kind": "file"})
    return {"entries": entries, "truncated": truncated or examined < len(matches)}


def workspace_files(operation, body, workspace_root=None):
    if operation not in {"list", "preview", "search"} or set(body) - {"root", "path", "hidden", "query", "follow_link"}:
        raise CoordinationError("Unknown file operation or fields.")
    root, relative = body.get("root"), body.get("path", "")
    query = body.get("query", "")
    if operation == "search":
        if not isinstance(query, str) or len(query) > 256:
            raise CoordinationError("Choose a shorter filename or path.")
        # Completion asks on every keystroke, for a folder still being typed or
        # one since removed. Neither has files to offer, and neither is a fault.
        if isinstance(root, str) and "\0" not in root and len(root) <= 4000 and not _is_directory(root):
            return {"entries": [], "truncated": False, "unavailable": True}
    if (not isinstance(root, str) or not os.path.isabs(root) or "\0" in root
            or not isinstance(relative, str) or "\0" in relative or "\\" in relative
            or PurePosixPath(relative).is_absolute() or ".." in relative.split("/")
            or type(body.get("hidden", False)) is not bool
            or type(body.get("follow_link", False)) is not bool or "follow_link" in body and operation != "preview"):
        raise CoordinationError("Choose a workspace and a relative file path.")
    try:
        root_path = Path(root).resolve(strict=True)
        if workspace_root and not root_path.is_relative_to(Path(workspace_root).resolve()):
            raise CoordinationError("Choose a folder within this workspace.")
        if not stat.S_ISDIR(root_path.stat().st_mode):
            if operation == "list":
                raise FolderUnavailableError("Choose a folder to browse.")
            raise CoordinationError("Choose a folder to browse.")
        if operation == "search":
            return _search(root_path, query)
        path = root_path.joinpath(*PurePosixPath(relative).parts).resolve(strict=True)
        # A file named by its full path may be a link, as a mention inside a folder
        # may not. The file it names stays within the workspace this server is given.
        linked = body.get("follow_link", False)
        if linked and workspace_root and not path.is_relative_to(Path(workspace_root).resolve()):
            raise CoordinationError("Symbolic link points outside this workspace.")
        if not linked and not path.is_relative_to(root_path):
            raise CoordinationError("Symbolic link points outside this folder.")
        if operation == "list":
            entries, truncated = [], False
            with os.scandir(path) as listing:
                for entry in listing:
                    if not body.get("hidden", False) and entry.name.startswith("."):
                        continue
                    if len(entries) == MAX_ENTRIES:
                        truncated = True
                        break
                    # Links are leaf nodes. Never recursively follow directory links.
                    link = entry.is_symlink()
                    entries.append({"name": entry.name,
                        "path": str(PurePosixPath(relative) / entry.name),
                        "directory": entry.is_dir(follow_symlinks=False), "symlink": link})
            entries.sort(key=lambda e: (not e["directory"], e["name"].casefold(), e["name"]))
            return {"entries": entries, "truncated": truncated}
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise CoordinationError("Only regular files can be previewed.")
            data = stream.read(MAX_PREVIEW_BYTES + 1)
        truncated = len(data) > MAX_PREVIEW_BYTES
        sample = data[:MAX_PREVIEW_BYTES]
        try:
            # A bounded read can end midway through a UTF-8 character.
            import codecs
            content = codecs.getincrementaldecoder("utf-8")().decode(sample, final=not truncated)
            if "\0" in content:
                raise UnicodeError
            return {"text": content, "truncated": truncated, "size": info.st_size, "binary": False}
        except UnicodeError:
            return {"text": "Preview unavailable for this file type. Use Open to view it in another app.",
                    "truncated": False, "size": info.st_size, "binary": True}
    except CoordinationError:
        raise  # A specific refusal names what to correct.
    except (OSError, ValueError, RuntimeError) as exc:
        if operation == "list":
            if isinstance(exc, (FileNotFoundError, NotADirectoryError, PermissionError)):
                raise FolderUnavailableError(
                    "Cannot access this file or folder. It may have moved or require permission.") from exc
            raise CoordinationError("Could not read this folder. Try Refresh.") from exc
        raise CoordinationError("Cannot access this file or folder. It may have moved or require permission.") from exc
