from __future__ import annotations

import fnmatch
import json
import logging
import os
import posixpath
import re
import sqlite3
import sys
import threading
import time
import uuid
import weakref
from collections.abc import Callable, Iterable
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .connection_use import ConnectionUse, close_unless_in_use
from .database_writer import SLOW_DATABASE_THRESHOLD_MS
from .sqlite_compatibility import clear_authorizer

ACTIVITIES = {
    "idle",
    "discussing",
    "planning",
    "implementing",
    "validating",
    "waiting",
}
RELEVANT_ACTIVITIES = {"planning", "implementing", "validating", "waiting"}
DEFAULT_STALE_AFTER_SECONDS = 30 * 60
DEFAULT_INBOX_POLL_SECONDS = 0.5
WAKEABLE_ACTIVITIES = {"idle", "waiting"}
WAKE_TRANSPORTS = {"managed-pty", "zellij"}
LEASE_MODES = {"write", "validation"}
MESSAGE_CLASSIFICATIONS = {"action_required", "deferred", "informational", "closure"}
CLIENTS = {"claude", "codex", "antigravity", "kimi", "muse"}
SCOPE_REQUEST_THREAD_PREFIX = "scope-request:"
_WILDCARD = re.compile(r"[*?[]")


class CoordinationError(RuntimeError):
    """A user-correctable coordination failure."""


class ConflictError(CoordinationError):
    def __init__(self, conflicts: list[dict[str, Any]]) -> None:
        super().__init__("The requested work conflicts with another live session.")
        self.conflicts = conflicts


class AmbiguousTargetError(CoordinationError):
    def __init__(self, bead_id: str, sessions: list[dict[str, Any]]) -> None:
        super().__init__(f"Bead {bead_id} is declared by more than one live session.")
        self.bead_id = bead_id
        self.sessions = sessions


class InboxTimeoutError(CoordinationError):
    def __init__(self, session_id: str, timeout_seconds: float) -> None:
        super().__init__(
            f"No message arrived for session {session_id} within {timeout_seconds}s."
        )
        self.session_id = session_id
        self.timeout_seconds = timeout_seconds


def default_database_path() -> Path:
    configured = os.environ.get("AGENT_COORD_DB")
    if configured:
        return Path(configured).expanduser()
    state_home = os.environ.get("XDG_STATE_HOME")
    base = Path(state_home).expanduser() if state_home else Path.home() / ".local/state"
    return base / "agent-coord" / "state.sqlite3"


def _iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()


def _json_scopes(value: str) -> list[str]:
    parsed = json.loads(value)
    if not isinstance(parsed, list) or not all(
        isinstance(item, str) for item in parsed
    ):
        raise CoordinationError("Stored write scope is invalid.")
    return parsed


TOOL_KINDS = {
    "run": {"bash", "commandexecution", "shell", "command", "localshell"},
    "edit": {"edit", "write", "apply_patch", "notebookedit", "filechange", "multiedit"},
    "read": {"read", "grep", "glob", "websearch", "webfetch", "ls"},
}


def tool_kind(name: str) -> str:
    """Classify a provider tool name into run, edit, read, or tool."""
    key = str(name or "").strip().lower()
    for kind, names in TOOL_KINDS.items():
        if key in names:
            return kind
    return "tool"


def _json_object(value: str | None) -> dict[str, Any] | None:
    if value is None:
        return None
    parsed = json.loads(value)
    if not isinstance(parsed, dict):
        raise CoordinationError("Stored JSON object is invalid.")
    return parsed


def _delegation_label(row: sqlite3.Row) -> str:
    label = f"Delegation {row['delegation_id']}"
    if row["bead_id"] is not None:
        label += f" for Bead {row['bead_id']}"
    return label


def _normalize_path(value: str, cwd: str) -> str:
    candidate = value.strip().replace("\\", "/")
    if not candidate:
        raise CoordinationError("Write scopes must not be empty.")
    cwd_path = Path(cwd).resolve()
    if os.path.isabs(candidate):
        try:
            candidate = Path(candidate).resolve().relative_to(cwd_path).as_posix()
        except ValueError as exc:
            raise CoordinationError(
                f"Write scope {value!r} is outside repository {cwd}."
            ) from exc
    candidate = posixpath.normpath(candidate)
    if candidate == ".." or candidate.startswith("../"):
        raise CoordinationError(f"Write scope {value!r} escapes the repository.")
    candidate = candidate.removeprefix("./")
    return candidate


def normalize_scope(value: str, cwd: str) -> str:
    if "," in value:
        raise CoordinationError(
            "A write scope must contain one path or glob, not a comma-separated list. "
            "Repeat --scope for each path. For filenames containing commas, scope their parent directory."
        )
    return _normalize_path(value, cwd)


def normalize_target_path(value: str, cwd: str) -> str:
    # Actual filenames can contain commas; only declarations reject the ambiguous syntax.
    return _normalize_path(value, cwd)


def path_is_in_scope(path: str, scope: str) -> bool:
    if scope in {".", "**", "**/*"}:
        return True
    if not _WILDCARD.search(scope):
        return path == scope or path.startswith(scope.rstrip("/") + "/")
    if scope.endswith("/**"):
        root = scope[:-3].rstrip("/")
        if path == root or path.startswith(root + "/"):
            return True
    pure_path = PurePosixPath(path)
    return pure_path.match(scope) or fnmatch.fnmatchcase(path, scope)


def _scope_root(scope: str) -> str:
    match = _WILDCARD.search(scope)
    if match is None:
        return scope.rstrip("/") or "."
    prefix = scope[: match.start()].rstrip("/")
    if not prefix:
        return "."
    if "/" in prefix and not scope[: match.start()].endswith("/"):
        prefix = prefix.rsplit("/", 1)[0]
    return prefix or "."


def derive_scope_cluster(scopes: Iterable[str], cwd: str) -> str | None:
    """Common directory of normalized scope prefixes, relative to the workspace.

    This is a structural fallback, not a guessed human domain. Exact files use
    their parent; directory scopes and glob prefixes keep their directory.
    Unrelated scopes share the workspace cluster (".").
    """
    directories = []
    for scope in scopes:
        match = _WILDCARD.search(scope)
        if match:
            prefix = scope[:match.start()]
            root = (prefix.rstrip("/") if prefix.endswith("/") else posixpath.dirname(prefix)) or "."
        else:
            root = scope.rstrip("/") or "."
        path = Path(cwd) / root
        if not match and (path.is_file() or (not path.is_dir() and PurePosixPath(root).suffix)):
            root = posixpath.dirname(root) or "."
        directories.append(root)
    return (posixpath.commonpath(directories) or ".") if directories else None


def _scope_components_overlap(left: str, right: str) -> bool:
    """Reject provably disjoint component globs; keep ambiguous pairs conservative."""
    if not _WILDCARD.search(left):
        return fnmatch.fnmatchcase(left, right)
    if not _WILDCARD.search(right):
        return fnmatch.fnmatchcase(right, left)
    left_prefix = left[:_WILDCARD.search(left).start()]
    right_prefix = right[:_WILDCARD.search(right).start()]
    if not (left_prefix.startswith(right_prefix) or right_prefix.startswith(left_prefix)):
        return False
    # A closing bracket ends a character class, so only text after it is fixed.
    left_suffix = re.split(r"[*?\[\]]", left)[-1]
    right_suffix = re.split(r"[*?\[\]]", right)[-1]
    return left_suffix.endswith(right_suffix) or right_suffix.endswith(left_suffix)


def scopes_overlap(left: str, right: str) -> bool:
    left, right = (posixpath.normpath(scope.replace("\\", "/")) for scope in (left, right))
    if "." in {left, right}:
        return True
    left_glob = _WILDCARD.search(left) is not None
    right_glob = _WILDCARD.search(right) is not None
    # Preserve the existing path matcher for concrete paths, including its
    # fnmatch compatibility. A failed match must not fall back to a shared root.
    if left_glob and not right_glob and path_is_in_scope(right, left):
        return True
    if right_glob and not left_glob and path_is_in_scope(left, right):
        return True
    if left_glob and right_glob and _scope_components_overlap(left, right):
        # fnmatch also lets * span separators. Keep possible intersections
        # under that compatibility behavior, even across different depths.
        return True
    # Scopes also own descendants of matched directories. Compare components
    # before permitting that suffix, so unrelated siblings never share a scope.
    # ** may consume zero or more components; ordinary globs consume one.
    a, b = (([""] if scope == "/" else scope.split("/")) + ["**"] for scope in (left, right))
    pending, seen = [(0, 0)], set()
    while pending:
        i, j = pending.pop()
        if (i, j) in seen:
            continue
        seen.add((i, j))
        if i == len(a) and j == len(b):
            return True
        if i < len(a) and a[i] == "**":
            pending.append((i + 1, j))
            if j < len(b):
                pending.append((i, j + 1))
        if j < len(b) and b[j] == "**":
            pending.append((i, j + 1))
            if i < len(a):
                pending.append((i + 1, j))
        if i < len(a) and j < len(b) and _scope_components_overlap(a[i], b[j]):
            pending.append((i + 1, j + 1))
    return False


_DEFAULT_FETCH_SIZE = object()


def _slow_read_operation():
    """Read code identifiers only, with no source lookup or retained frames."""
    frame = sys._getframe(1)
    try:
        for _ in range(16):
            if frame is None:
                break
            module = os.path.splitext(os.path.basename(frame.f_code.co_filename))[0]
            if module not in {"store", "contextlib"}:
                return (module + "." + frame.f_code.co_name)[:100]
            frame = frame.f_back
        return "database.read"
    finally:
        del frame


class _StoreCursor(sqlite3.Cursor):
    """Time SQLite calls without tracing statements or timing every result row."""

    def _timed(self, phase, method, *args):
        started = time.perf_counter()
        failed = error_code = 0
        try:
            return method(*args)
        except BaseException as error:
            failed = 1
            error_code = getattr(error, "sqlite_errorcode", 0)
            raise
        finally:
            duration = (time.perf_counter() - started) * 1000
            if duration >= SLOW_DATABASE_THRESHOLD_MS:
                self.connection._record_slow_phase(phase, duration, failed, error_code)

    def execute(self, sql, parameters=(), /):
        if isinstance(sql, str) and not getattr(self.connection, "_applying_internal_pragma", False) and "pragma" in sql.lower():
            self.connection._pragma_tainted = True
        return self._timed("statement.execute", super().execute, sql, parameters)

    def executemany(self, sql, parameters, /):
        return self._timed("statement.executemany", super().executemany, sql, parameters)

    def executescript(self, script, /):
        if isinstance(script, str) and "pragma" in script.lower():
            self.connection._pragma_tainted = True
        return self._timed("statement.executescript", super().executescript, script)

    def fetchall(self):
        return self._timed("statement.fetchall", super().fetchall)

    def fetchmany(self, size=_DEFAULT_FETCH_SIZE):
        args = () if size is _DEFAULT_FETCH_SIZE else (size,)
        return self._timed("statement.fetchmany", super().fetchmany, *args)


class _StoreConnection(sqlite3.Connection):
    """A store connection that can end every statement before it is reused."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.open_cursors: weakref.WeakSet = weakref.WeakSet()
        self.settings: tuple[int, int] | None = None
        self._diagnostic_context = None
        self.automatic_checkpoint_pages = None
        self._pragma_tainted: bool = False
        self._applying_internal_pragma: bool = False
        self._cached_busy_timeout: int | None = None
        self._cached_query_only: int | None = None

    def cursor(self, factory: Any = _StoreCursor) -> sqlite3.Cursor:
        cursor = super().cursor(factory)
        self.open_cursors.add(cursor)
        return cursor

    # The built-in shortcuts create cursors without calling cursor().
    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql: str, parameters: Any, /) -> sqlite3.Cursor:
        return self.cursor().executemany(sql, parameters)

    def executescript(self, script: str, /) -> sqlite3.Cursor:
        return self.cursor().executescript(script)

    def _record_slow_phase(self, phase, duration, failed, error_code, transaction_open=0):
        if self._diagnostic_context is None:
            return
        writer, operation, reading, scope_id = self._diagnostic_context
        try:
            if reading and operation == "database.read":
                operation = _slow_read_operation()
            writer.record_slow_operation(phase, operation, duration, read_only=reading,
                failed=failed, error_code=error_code, transaction_open=transaction_open,
                connection_id=id(self), scope_id=scope_id, total_changes=self.total_changes)
        except Exception:
            # Diagnostics must never replace a SQLite failure or make a
            # successfully committed transaction appear to have failed.
            pass

    def _timed_transaction(self, phase, method, *args):
        try:
            transaction_open = int(self.in_transaction)
        except sqlite3.Error:
            transaction_open = 0  # Let the real SQLite method report closure.
        started = time.perf_counter()
        failed = error_code = 0
        try:
            return method(*args)
        except BaseException as error:
            failed = 1
            error_code = getattr(error, "sqlite_errorcode", 0)
            raise
        finally:
            duration = (time.perf_counter() - started) * 1000
            if duration >= SLOW_DATABASE_THRESHOLD_MS:
                self._record_slow_phase(phase, duration, failed, error_code, transaction_open)

    def __exit__(self, exc_type, exc_value, traceback):
        # SQLite's context manager includes commit-error rollback behavior.
        # Delegate it intact; calling commit()/rollback() ourselves differs.
        phase = "transaction.rollback" if exc_type is not None else "transaction.commit"
        return self._timed_transaction(phase, super().__exit__, exc_type, exc_value, traceback)

    def commit(self):
        return self._timed_transaction("transaction.commit", super().commit)

    def rollback(self):
        return self._timed_transaction("transaction.rollback", super().rollback)

    def end_statements(self) -> None:
        # An unfinished SELECT would keep an old read snapshot for the next use.
        for cursor in list(self.open_cursors):
            cursor.close()


class _SharedTransaction:
    """Borrowed transaction: nested BEGIN cannot commit the caller's work."""

    def __init__(self, connection):
        self.connection = connection
        self.read_depth = 0

    @contextmanager
    def reading(self):
        def authorize(action, first, second, *_):
            writes = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                      sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_ALTER_TABLE,
                      sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_ATTACH,
                      sqlite3.SQLITE_DETACH, sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT}
            return sqlite3.SQLITE_DENY if action in writes or action == sqlite3.SQLITE_PRAGMA and second is not None else sqlite3.SQLITE_OK
        if self.read_depth == 0:
            self.connection.set_authorizer(authorize)
        self.read_depth += 1
        try:
            yield self
        finally:
            self.read_depth -= 1
            if self.read_depth == 0:
                clear_authorizer(self.connection)

    def execute(self, sql, parameters=()):
        statement = sql.strip().rstrip(";").upper()
        if statement in {"BEGIN", "BEGIN IMMEDIATE", "BEGIN DEFERRED", "BEGIN EXCLUSIVE"}:
            return self.connection.execute("SELECT 1")
        if statement in {"COMMIT", "END", "ROLLBACK"}:
            raise CoordinationError("A borrowed projection transaction cannot end its outer transaction.")
        return self.connection.execute(sql, parameters)

    def commit(self):
        raise CoordinationError("Only the projection owner can commit.")

    def rollback(self):
        raise CoordinationError("Only the projection owner can roll back.")

    def executescript(self, *_):
        raise CoordinationError("Scripts cannot run in a borrowed projection transaction.")

    def __getattr__(self, name):
        return getattr(self.connection, name)


class _IdleConnection:
    """One thread's reusable store connection, closed with the thread or store."""

    def __init__(self) -> None:
        self.use = ConnectionUse()
        self.lock = self.use.lock
        self.connection: _StoreConnection | None = None
        self.factory: Callable[[], Any] = lambda: None
        self.file_identity: tuple[int, int] | None = None
        self.closer: weakref.finalize | None = None

    @property
    def in_use(self) -> bool:
        return self.use.active

    @in_use.setter
    def in_use(self, active: bool) -> None:
        self.use.active = active

    def _keep_locked(self, connection: _StoreConnection, factory: Any, file_identity: tuple[int, int]) -> None:
        self._discard_locked()
        # Weak, so a replaced factory cannot keep its store alive.
        self.factory = weakref.ref(factory)
        self.connection = connection
        self.file_identity = file_identity
        # Unlike __del__, this runs before garbage collection can finalize the
        # connection along with the store's reference cycle, and at exit. A
        # daemon thread can still be reading then, so only idle ones close.
        self.closer = weakref.finalize(self, close_unless_in_use, connection, self.use)

    def keep(self, connection: _StoreConnection, factory: Any, file_identity: tuple[int, int]) -> None:
        with self.lock:
            self._keep_locked(connection, factory, file_identity)

    def _discard_locked(self) -> None:
        if self.closer is not None:
            self.closer.detach()
        if self.connection is not None:
            self.connection.close()
        self.connection, self.closer = None, None
        self.file_identity = None
        self.factory = lambda: None

    def discard(self) -> None:
        with self.lock:
            self._discard_locked()

    def discard_if_idle(self) -> None:
        with self.lock:
            if not self.in_use:
                self._discard_locked()


class CoordinationStore:
    def __init__(
        self,
        database_path: str | Path | None = None,
        *,
        stale_after_seconds: int | None = None,
        clock: Any = time.time,
        read_only: bool = False,
    ) -> None:
        self.database_path = Path(database_path or default_database_path()).expanduser().resolve()
        self._database_identity = str(self.database_path)
        configured_stale = os.environ.get("AGENT_COORD_STALE_AFTER_SECONDS")
        self.stale_after_seconds = stale_after_seconds or int(
            configured_stale or DEFAULT_STALE_AFTER_SECONDS
        )
        self.clock = clock
        self.read_only = read_only
        self._idle_connections = threading.local()
        self._idle_holder_registry: weakref.WeakSet[_IdleConnection] = weakref.WeakSet()
        self._idle_registry_lock = threading.Lock()
        self._connection_options = threading.local()
        from .database_writer import writer_for
        self._writer = writer_for(self.database_path)
        self._process_id = os.getpid()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        from .desktop_runtime import schema_access
        from .browser_persistence import database_busy
        from .threads import ThreadStore
        from .thread_usage import ThreadUsageStore
        from .asks import AskStore
        try:
            with schema_access(self.database_path, read_only=read_only) as initialize:
                # Constructors perform idempotent schema/data upgrades. Retry
                # only this bookkeeping, before any command (especially send
                # or reply) can create a message or trigger external work.
                # Each SQLite lock wait is already bounded by busy_timeout.
                for attempt in range(3):
                    try:
                        if initialize:
                            self._initialize()
                        self.threads = ThreadStore(self, initialize=initialize)
                        self.usage = ThreadUsageStore(self, initialize=initialize)
                        self.asks = AskStore(self, initialize=initialize)
                        if initialize:
                            from .execution_state import initialize as initialize_execution
                            from .desktop_runtime import schema_fingerprint
                            with self._connection() as db:
                                initialize_execution(db)
                                db.execute("CREATE TABLE IF NOT EXISTS coordination_schema (id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL, schema_cookie INTEGER NOT NULL)")
                                if "schema_cookie" not in {row["name"] for row in db.execute("PRAGMA table_info(coordination_schema)")}:
                                    db.execute("ALTER TABLE coordination_schema ADD COLUMN schema_cookie INTEGER NOT NULL DEFAULT 0")
                                cookie = db.execute("PRAGMA schema_version").fetchone()[0]
                                db.execute("INSERT OR REPLACE INTO coordination_schema VALUES (1, ?, ?)", (schema_fingerprint(), cookie))
                        break
                    except sqlite3.OperationalError as exc:
                        if not database_busy(exc):
                            raise
                        if attempt == 2:
                            raise CoordinationError(
                                "Agent Coord database remained busy during initialization "
                                "after 3 attempts. Try again shortly."
                            ) from exc
                        time.sleep(0.1 * (2 ** attempt))
        except CoordinationError:
            raise
        except RuntimeError as exc:
            raise CoordinationError(str(exc)) from exc

    def _connect(self) -> sqlite3.Connection:
        # Only the owning thread uses a connection; an idle one may be closed
        # by whichever thread releases the store.
        reading = self.read_only or getattr(self._connection_options, "reading", False)
        target = self.database_path.resolve().as_uri() + "?mode=ro" if reading else self.database_path
        started = time.perf_counter()
        connection = None
        failed = error_code = 0
        try:
            connection = sqlite3.connect(target, timeout=5.0, uri=reading,
                                         factory=_StoreConnection, check_same_thread=False)
        except BaseException as error:
            failed = 1
            error_code = getattr(error, "sqlite_errorcode", 0)
            raise
        finally:
            duration = (time.perf_counter() - started) * 1000
            if duration >= SLOW_DATABASE_THRESHOLD_MS:
                try:
                    writer, operation, _, scope_id = self._connection_diagnostic_context(reading)
                    if reading and operation == "database.read":
                        operation = _slow_read_operation()
                    writer.record_slow_operation("connection.open", operation, duration,
                        read_only=reading, failed=failed, error_code=error_code,
                        connection_id=id(connection) if connection is not None else 0, scope_id=scope_id)
                except Exception:
                    pass  # Diagnostics cannot replace an open result or error.
        self._bind_connection_diagnostics(connection, reading)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        if not reading:
            connection.execute("PRAGMA synchronous = NORMAL")
        return connection

    def _bind_connection_diagnostics(self, connection, reading):
        if not isinstance(connection, _StoreConnection):
            return
        connection._diagnostic_context = self._connection_diagnostic_context(reading)

    def _connection_diagnostic_context(self, reading):
        operation = getattr(self._connection_options, "operation", None)
        own_scope = self._writer.owner == threading.get_ident()
        name = (operation[0] if operation else self._writer.active_operation if own_scope
                else "database.read" if reading else "database.write")
        return (self._writer, name, reading, self._writer.active_scope_id if own_scope else 0)

    @contextmanager
    def connection_timeout(self, milliseconds):
        """Bound SQLite waits for every nested connection on this worker."""
        if type(milliseconds) is not int or milliseconds < 0:
            raise ValueError("Connection timeout must be nonnegative milliseconds.")
        previous = getattr(self._connection_options, "timeout", None)
        self._connection_options.timeout = milliseconds
        try:
            yield
        finally:
            self._connection_options.timeout = previous

    @contextmanager
    def reading(self):
        """Enforce a query-only boundary, including nested store operations."""
        previous = getattr(self._connection_options, "reading", False)
        self._connection_options.reading = True
        try:
            yield self
        finally:
            self._connection_options.reading = previous

    @contextmanager
    def _connection(self):
        if os.getpid() != self._process_id:
            raise CoordinationError("A CoordinationStore cannot be reused after a process fork; create a new store in the child.")
        shared = getattr(self._connection_options, "shared_transaction", None)
        if shared is not None:
            # An explicitly supplied transaction is not an independent nested
            # connection. Its outer owner alone commits or rolls it back.
            reading = self.read_only or getattr(self._connection_options, "reading", False)
            with shared.reading() if reading else nullcontext():
                yield shared
            return
        from .runtime_requests import connection_ownership
        reading = self.read_only or getattr(self._connection_options, "reading", False)
        if reading:
            with self._local_connection() as connection:
                yield connection
            return
        from .desktop_runtime import _OWNED_DATABASES
        if self._database_identity in _OWNED_DATABASES:
            # Ownership is already verified in this process. Avoid repeated
            # filesystem canonicalization on every scope; writer admission
            # still applies across every runtime thread and store instance.
            with self._local_connection() as connection:
                yield connection
            return
        # A direct library caller may read alongside the owner, but only the
        # owner (or a standalone transaction holding its lock) can mutate.
        # CLI/hooks route complete operations before reaching this boundary.
        milliseconds = getattr(self._connection_options, "timeout", None)
        with connection_ownership(self.database_path, timeout=5 if milliseconds is None else milliseconds / 1000) as owner:
            if owner:
                with self._local_connection() as connection:
                    yield connection
            else:
                with self.reading(), self._local_connection() as connection:
                    yield connection

    @contextmanager
    def sharing_transaction(self, connection):
        """Pass an existing write transaction through composed store services.

        Independent nested connections remain read-only. This opt-in boundary
        is reserved for finite coordinator projection callbacks, which must not
        perform provider I/O, sleep, or commit the caller's transaction.
        """
        if not connection.in_transaction or self._writer.owner != threading.get_ident():
            raise CoordinationError("Sharing requires the admitted current write transaction.")
        previous = getattr(self._connection_options, "shared_transaction", None)
        self._connection_options.shared_transaction = _SharedTransaction(connection)
        try:
            yield connection
        finally:
            self._connection_options.shared_transaction = previous

    @contextmanager
    def _local_connection(self):
        if self.read_only or getattr(self._connection_options, "reading", False):
            with self._ungated_connection() as connection:
                yield connection
            return
        operation = getattr(self._connection_options, "operation", None)
        named_operation = operation is not None
        if operation is None:
            frame = sys._getframe(1)
            while frame:
                stem = os.path.splitext(os.path.basename(frame.f_code.co_filename))[0]
                if stem not in {"store", "contextlib"}:
                    operation = (stem + "." + frame.f_code.co_name, "foreground")
                    break
                frame = frame.f_back
            else:
                operation = ("database", "foreground")
            del frame
        milliseconds = getattr(self._connection_options, "timeout", None)
        # Opening a handle can wait on filesystem I/O or Python's GIL. It has
        # no transaction to serialize and must not occupy writer admission.
        # Decide nested read-only access before checkout: a second handle must
        # not wait for the write lock held by its caller on this same thread.
        nested = self._writer.owner == threading.get_ident()
        with (self.reading() if nested else nullcontext()), self._ungated_connection(transaction=False) as connection:
            with self._writer.reserve(object(), timeout=5 if milliseconds is None else milliseconds / 1000,
                                      operation=operation[0], priority=operation[1], named=named_operation):
                self._bind_connection_diagnostics(connection, nested)
                try:
                    with connection:
                        yield connection
                    if (isinstance(connection, _StoreConnection) and connection.settings is not None
                            and not connection.in_transaction):
                        try:
                            # WITH ... INSERT ... RETURNING can retain a write
                            # while in_transaction is false. Finish statements
                            # before another writer may acquire admission.
                            connection.end_statements()
                        except (sqlite3.Error, TypeError):
                            connection.settings = None
                            connection.close()
                    else:
                        # Custom and nested handles cannot be retained. Close
                        # them while any unfinished statement is still gated.
                        if isinstance(connection, _StoreConnection):
                            connection.settings = None
                        connection.close()
                except BaseException:
                    # SQLite's context manager already attempted rollback;
                    # close_v2 alone leaves referenced statements alive, so
                    # finish tracked cursors before disposing the handle.
                    try:
                        if isinstance(connection, _StoreConnection):
                            connection.end_statements()
                    finally:
                        connection.close()
                    raise

    @contextmanager
    def database_operation(self, name, *, priority="foreground"):
        """Name finite database work for diagnostics without storing its data."""
        if not isinstance(name, str) or not name or len(name) > 100:
            raise ValueError("Database operation name must contain 1–100 characters.")
        if priority not in {"foreground", "background"}:
            raise ValueError("Invalid database operation priority.")
        previous = getattr(self._connection_options, "operation", None)
        self._connection_options.operation = (name, priority)
        try:
            yield
        finally:
            self._connection_options.operation = previous

    def database_metrics(self):
        if os.getpid() != self._process_id:
            raise CoordinationError("Create a new CoordinationStore after a process fork before reading metrics.")
        return self._writer.snapshot()

    def close_idle_connections(self) -> None:
        search = getattr(self, "_search_store_instance", None)
        if search is not None:
            search.close()
        transcripts = getattr(self, "_transcript_store", None)
        if transcripts is not None:
            transcripts.close()
        with self._idle_registry_lock:
            holders = list(self._idle_holder_registry)
        for holder in holders:
            holder.discard_if_idle()

    @contextmanager
    def _ungated_connection(self, *, transaction=True):
        # A new connection parses the whole schema, which dominated backend
        # CPU under concurrent polling. Reuse one idle connection per thread.
        # A nested use gets its own connection so an inner commit cannot end
        # the outer transaction.
        reading = self.read_only or getattr(self._connection_options, "reading", False)
        # Keep read-only handles separately: a mode=ro connection cannot serve
        # a later write, but discarding it after every read repeatedly reparses
        # the schema and loses SQLite's page cache during one request.
        slot = "reader" if reading else "holder"
        idle = getattr(self, "_idle_connections", None)
        file_identity = self._database_file_identity()
        if idle is not None:
            # Detached readers can outlive an atomic database replacement.
            # Retire both idle slots so a reader-only poll also releases an
            # obsolete writer. Never close an enclosing active transaction.
            for name in ("reader", "holder"):
                cached = getattr(idle, name, None)
                if cached is not None:
                    with cached.lock:
                        if not cached.in_use and cached.file_identity != file_identity:
                            cached._discard_locked()
        holder = None if idle is None else getattr(idle, slot, None)
        if idle is not None and holder is None:
            holder = _IdleConnection()
            with self._idle_registry_lock:
                self._idle_holder_registry.add(holder)
            setattr(idle, slot, holder)
        factory = getattr(self._connect, "__func__", self._connect)
        connection = None
        checked_out = False
        if holder is not None:
            with holder.lock:
                if not holder.in_use:
                    holder.in_use = True
                    checked_out = True
                    if holder.connection is not None and holder.factory() is factory:
                        connection = holder.connection
                    else:
                        holder._discard_locked()
        nested = not checked_out

        def _internal_pragma(conn, sql_stmt: str):
            if isinstance(conn, _StoreConnection):
                conn._applying_internal_pragma = True
                try:
                    return conn.execute(sql_stmt)
                finally:
                    conn._applying_internal_pragma = False
            return conn.execute(sql_stmt)

        reusable = False
        fresh = False
        try:
            timeout = getattr(self._connection_options, "timeout", None)
            if checked_out and connection is not None:
                self._bind_connection_diagnostics(connection, reading)
                try:
                    connection.row_factory = sqlite3.Row
                    target_timeout = connection.settings[0] if timeout is None else timeout
                    tainted = getattr(connection, "_pragma_tainted", False)
                    if tainted or getattr(connection, "_cached_busy_timeout", None) != target_timeout:
                        _internal_pragma(connection, f"PRAGMA busy_timeout = {target_timeout}")
                        if isinstance(connection, _StoreConnection):
                            connection._cached_busy_timeout = target_timeout
                    if tainted:
                        if not reading and _internal_pragma(connection, "PRAGMA synchronous").fetchone()[0] != 1:
                            _internal_pragma(connection, "PRAGMA synchronous=NORMAL")
                        if _internal_pragma(connection, "PRAGMA foreign_keys").fetchone()[0] != connection.settings[1]:
                            _internal_pragma(connection, f"PRAGMA foreign_keys = {connection.settings[1]}")
                except sqlite3.Error:
                    connection = None
                    with holder.lock:
                        holder._discard_locked()
            fresh = connection is None
            if fresh:
                connection = self._connect()
                if file_identity is None:
                    # The initial writer may have created the database.
                    file_identity = self._database_file_identity()
                if not nested and isinstance(connection, _StoreConnection):
                    connection.settings = (_internal_pragma(connection, "PRAGMA busy_timeout").fetchone()[0],
                                           _internal_pragma(connection, "PRAGMA foreign_keys").fetchone()[0])
                    connection._cached_busy_timeout = connection.settings[0]
                    connection._pragma_tainted = False
                if timeout is not None:
                    _internal_pragma(connection, f"PRAGMA busy_timeout = {timeout}")
                    if isinstance(connection, _StoreConnection):
                        connection._cached_busy_timeout = timeout
            elif nested and timeout is not None:
                _internal_pragma(connection, f"PRAGMA busy_timeout = {timeout}")
            if not reading:
                from .database_checkpoint import automatic_checkpoint_pages
                pages = automatic_checkpoint_pages(self._database_identity)
                if getattr(connection, "automatic_checkpoint_pages", None) != pages:
                    _internal_pragma(connection, f"PRAGMA wal_autocheckpoint = {pages}")
                    if isinstance(connection, _StoreConnection):
                        connection.automatic_checkpoint_pages = pages
            # This setter also expires statements on an unchanged connection.
            desired_query_only = int(reading)
            if (fresh or getattr(connection, "_pragma_tainted", False)
                    or getattr(connection, "_cached_query_only", None) != desired_query_only):
                if fresh or _internal_pragma(connection, "PRAGMA query_only").fetchone()[0] != desired_query_only:
                    _internal_pragma(connection, f"PRAGMA query_only = {desired_query_only}")
                if isinstance(connection, _StoreConnection):
                    connection._cached_query_only = desired_query_only
                    connection._pragma_tainted = False
            with (connection if transaction else nullcontext()):
                yield connection
            reusable = (not nested and isinstance(connection, _StoreConnection)
                        and connection.settings is not None and not connection.in_transaction
                        and file_identity is not None
                        and file_identity == self._database_file_identity())
        finally:
            if reusable and connection is not None:
                try:
                    if transaction:
                        connection.end_statements()
                    if fresh:
                        with holder.lock:
                            holder._keep_locked(connection, factory, file_identity)
                            holder.in_use = False
                            checked_out = False
                except (sqlite3.Error, TypeError):
                    reusable = False
            if reusable and checked_out:
                with holder.lock:
                    holder.in_use = False
                    checked_out = False
            if not reusable:
                if checked_out:
                    try:
                        if connection is not None and holder.connection is not connection:
                            connection.close()
                    finally:
                        with holder.lock:
                            if holder.connection is connection and connection is not None:
                                holder._discard_locked()
                            holder.in_use = False
                elif connection is not None:
                    connection.close()

    def _database_file_identity(self):
        from .desktop_runtime import _OWNED_DATABASES
        owned = self._database_identity in _OWNED_DATABASES
        if owned:
            cached = getattr(self, "_owned_file_identity", None)
            if cached is not None:
                return cached
        try:
            status = self.database_path.stat()
        except FileNotFoundError:
            return None
        identity = (status.st_dev, status.st_ino)
        if owned:
            self._owned_file_identity = identity
        return identity

    @property
    def transcripts(self):
        instance = getattr(self, "_transcript_store", None)
        if instance is None:
            from .transcript_store import TranscriptStore
            instance = self._transcript_store = TranscriptStore(self)
        return instance

    @property
    def search_store(self):
        instance = getattr(self, "_search_store_instance", None)
        if instance is None:
            from .search_store import SearchStore
            instance = self._search_store_instance = SearchStore(self.database_path)
        return instance

    def _initialize(self) -> None:
        from .transcript_store import ensure_schema as ensure_transcript_schema
        from .ui_error_alerts import ensure_schema as ensure_ui_error_alert_schema
        from .native_subagent_index import ensure_schema as ensure_native_subagent_schema
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
            ensure_transcript_schema(connection)
            ensure_ui_error_alert_schema(connection)
            ensure_native_subagent_schema(connection)
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    client TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    name TEXT,
                    activity TEXT NOT NULL,
                    bead_id TEXT,
                    write_scope_json TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    ended_at REAL,
                    turn_active INTEGER NOT NULL DEFAULT 0,
                    lease_mode TEXT NOT NULL DEFAULT 'write',
                    scope_requested_at REAL,
                    last_tool_json TEXT
                );

                CREATE INDEX IF NOT EXISTS sessions_bead_idx
                    ON sessions(bead_id) WHERE bead_id IS NOT NULL;
                CREATE INDEX IF NOT EXISTS sessions_cwd_idx ON sessions(cwd);

                CREATE TABLE IF NOT EXISTS hook_startup_context (
                    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
                    native_id TEXT NOT NULL,
                    PRIMARY KEY (session_id, native_id)
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender_session_id TEXT NOT NULL,
                    recipient_session_id TEXT NOT NULL,
                    body TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    delivered_at REAL,
                    acknowledged_at REAL,
                    classification TEXT NOT NULL DEFAULT 'action_required',
                    thread_id TEXT NOT NULL DEFAULT '',
                    reply_required INTEGER NOT NULL DEFAULT 1,
                    in_reply_to INTEGER REFERENCES messages(id),
                    FOREIGN KEY(sender_session_id) REFERENCES sessions(session_id),
                    FOREIGN KEY(recipient_session_id) REFERENCES sessions(session_id)
                );

                CREATE INDEX IF NOT EXISTS messages_recipient_idx
                    ON messages(recipient_session_id, delivered_at, acknowledged_at);

                CREATE TABLE IF NOT EXISTS message_requests (
                    sender_session_id TEXT NOT NULL, request_id TEXT NOT NULL,
                    operation TEXT NOT NULL, arguments_json TEXT NOT NULL,
                    message_id INTEGER NOT NULL REFERENCES messages(id),
                    PRIMARY KEY(sender_session_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS message_delivery_attempts (
                    message_id INTEGER NOT NULL, turn_id TEXT NOT NULL,
                    attempted_at REAL NOT NULL, submitted_at REAL, error TEXT,
                    full_body INTEGER NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'prompt', provider_turn_id TEXT,
                    boundary_id TEXT, evidence TEXT,
                    PRIMARY KEY(message_id, turn_id)
                );
                CREATE TABLE IF NOT EXISTS message_addressees (
                    message_id INTEGER PRIMARY KEY REFERENCES messages(id),
                    addressee_session_id TEXT NOT NULL,
                    role_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS message_body_reads (
                    message_id INTEGER NOT NULL, start_offset INTEGER NOT NULL,
                    end_offset INTEGER NOT NULL,
                    PRIMARY KEY(message_id, start_offset)
                );

                CREATE TABLE IF NOT EXISTS zellij_wake_targets (
                    session_id TEXT PRIMARY KEY,
                    zellij_session TEXT NOT NULL,
                    pane_id TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    watcher_pid INTEGER,
                    registered_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_checked_at REAL,
                    last_wake_at REAL,
                    last_error TEXT,
                    FOREIGN KEY(session_id) REFERENCES sessions(session_id)
                );

                CREATE TABLE IF NOT EXISTS wake_targets (
                    session_id TEXT PRIMARY KEY,
                    transport TEXT NOT NULL,
                    endpoint_json TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    watcher_pid INTEGER,
                    registered_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_checked_at REAL,
                    last_wake_at REAL,
                    last_error TEXT,
                    FOREIGN KEY(session_id) REFERENCES sessions(session_id)
                );

                CREATE TABLE IF NOT EXISTS message_wake_attempts (
                    message_id INTEGER PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    attempted_at REAL NOT NULL,
                    outcome TEXT NOT NULL,
                    detail TEXT,
                    FOREIGN KEY(message_id) REFERENCES messages(id),
                    FOREIGN KEY(session_id) REFERENCES sessions(session_id)
                );

                CREATE TABLE IF NOT EXISTS delegations (
                    delegation_id TEXT PRIMARY KEY,
                    parent_session_id TEXT NOT NULL,
                    child_session_id TEXT,
                    client TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    bead_id TEXT,
                    write_scope_json TEXT NOT NULL,
                    instructions TEXT NOT NULL,
                    name TEXT,
                    status TEXT NOT NULL,
                    zellij_session TEXT,
                    pane_id TEXT,
                    mode TEXT NOT NULL,
                    lease_mode TEXT NOT NULL DEFAULT 'write',
                    bypass_hook_trust INTEGER NOT NULL DEFAULT 0,
                    model TEXT,
                    reasoning_effort TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    completed_at REAL,
                    result_message TEXT,
                    error TEXT,
                    token_usage_json TEXT,
                    token_usage_captured_at REAL,
                    token_usage_capture_event TEXT,
                    token_usage_artifact_path TEXT,
                    token_usage_error TEXT,
                    runtime_kind TEXT NOT NULL DEFAULT 'zellij',
                    supervisor_pid INTEGER,
                    child_pid INTEGER,
                    output_log_path TEXT,
                    runtime_started_at REAL,
                    runtime_exited_at REAL,
                    runtime_exit_code INTEGER,
                    FOREIGN KEY(parent_session_id) REFERENCES sessions(session_id),
                    FOREIGN KEY(child_session_id) REFERENCES sessions(session_id)
                );

                CREATE UNIQUE INDEX IF NOT EXISTS delegations_active_work_idx
                    ON delegations(cwd, bead_id)
                    WHERE status IN ('launching', 'launched', 'attached');
                CREATE INDEX IF NOT EXISTS delegations_parent_idx
                    ON delegations(parent_session_id, created_at);
                CREATE INDEX IF NOT EXISTS delegations_child_idx
                    ON delegations(child_session_id)
                    WHERE child_session_id IS NOT NULL;
                """
            )
            delivery_columns = {row['name'] for row in connection.execute('PRAGMA table_info(message_delivery_attempts)')}
            for column, definition in (("channel", "TEXT NOT NULL DEFAULT 'prompt'"),
                                       ("provider_turn_id", "TEXT"), ("boundary_id", "TEXT"), ("evidence", "TEXT")):
                if column not in delivery_columns:
                    connection.execute(f"ALTER TABLE message_delivery_attempts ADD COLUMN {column} {definition}")
            connection.execute("CREATE INDEX IF NOT EXISTS message_delivery_turn_idx ON message_delivery_attempts(provider_turn_id, channel)")
            session_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(sessions)")
            }
            if "last_context_revision" not in session_columns:
                connection.execute("ALTER TABLE sessions ADD COLUMN last_context_revision INTEGER NOT NULL DEFAULT 0")
            if "last_context_json" not in session_columns:
                connection.execute("ALTER TABLE sessions ADD COLUMN last_context_json TEXT")
            if "turn_active" not in session_columns:
                connection.execute(
                    "ALTER TABLE sessions ADD COLUMN turn_active "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "lease_mode" not in session_columns:
                connection.execute(
                    "ALTER TABLE sessions ADD COLUMN lease_mode "
                    "TEXT NOT NULL DEFAULT 'write'"
                )
            if "scope_requested_at" not in session_columns:
                connection.execute(
                    "ALTER TABLE sessions ADD COLUMN scope_requested_at REAL"
                )
            if "last_tool_json" not in session_columns:
                connection.execute(
                    "ALTER TABLE sessions ADD COLUMN last_tool_json TEXT"
                )
            message_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(messages)")
            }
            if "classification" not in message_columns:
                connection.execute(
                    "ALTER TABLE messages ADD COLUMN classification "
                    "TEXT NOT NULL DEFAULT 'action_required'"
                )
            if "thread_id" not in message_columns:
                connection.execute(
                    "ALTER TABLE messages ADD COLUMN thread_id "
                    "TEXT NOT NULL DEFAULT ''"
                )
            if "reply_required" not in message_columns:
                # Existing rows predate classified messages, whose historical
                # behavior was to request a response. Preserve that contract.
                connection.execute(
                    "ALTER TABLE messages ADD COLUMN reply_required "
                    "INTEGER NOT NULL DEFAULT 1"
                )
            if "in_reply_to" not in message_columns:
                connection.execute(
                    "ALTER TABLE messages ADD COLUMN in_reply_to INTEGER REFERENCES messages(id)"
                )
            connection.execute(
                """
                UPDATE messages
                SET thread_id = 'legacy:' || id
                WHERE thread_id IS NULL OR thread_id = ''
                """
            )
            for column, definition in (("sender_turn_id", "TEXT"), ("recipient_turn_id", "TEXT"),
                                       ("wake_turn_id", "TEXT"), ("suppressed_at", "REAL"),
                                       ("context_lifecycle_json", "TEXT")):
                if column not in message_columns:
                    connection.execute(f"ALTER TABLE messages ADD COLUMN {column} {definition}")
            connection.executescript("""
                CREATE INDEX IF NOT EXISTS messages_sender_idx ON messages(sender_session_id, id);
                CREATE INDEX IF NOT EXISTS messages_recipient_sequence_idx ON messages(recipient_session_id, id);
                CREATE INDEX IF NOT EXISTS messages_exchange_idx ON messages(thread_id, id);
                -- Thread lists find agent-woken turns on every build.
                CREATE INDEX IF NOT EXISTS messages_wake_turn_idx
                    ON messages(recipient_session_id, wake_turn_id) WHERE wake_turn_id IS NOT NULL;
                CREATE TABLE IF NOT EXISTS message_changes (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    sender_session_id TEXT NOT NULL, recipient_session_id TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS message_inserted AFTER INSERT ON messages BEGIN
                    INSERT INTO message_changes(sender_session_id, recipient_session_id)
                    VALUES (NEW.sender_session_id, NEW.recipient_session_id);
                END;
                CREATE TRIGGER IF NOT EXISTS message_updated AFTER UPDATE ON messages
                WHEN OLD.delivered_at IS NOT NEW.delivered_at OR OLD.acknowledged_at IS NOT NEW.acknowledged_at
                    OR OLD.wake_turn_id IS NOT NEW.wake_turn_id OR OLD.recipient_turn_id IS NOT NEW.recipient_turn_id
                    OR OLD.suppressed_at IS NOT NEW.suppressed_at
                BEGIN
                    INSERT INTO message_changes(sender_session_id, recipient_session_id)
                    VALUES (NEW.sender_session_id, NEW.recipient_session_id);
                END;
            """)
            delegation_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(delegations)")
            }
            if "bypass_hook_trust" not in delegation_columns:
                connection.execute(
                    "ALTER TABLE delegations ADD COLUMN bypass_hook_trust "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "model" not in delegation_columns:
                connection.execute("ALTER TABLE delegations ADD COLUMN model TEXT")
            if "reasoning_effort" not in delegation_columns:
                connection.execute(
                    "ALTER TABLE delegations ADD COLUMN reasoning_effort TEXT"
                )
            if "lease_mode" not in delegation_columns:
                connection.execute(
                    "ALTER TABLE delegations ADD COLUMN lease_mode "
                    "TEXT NOT NULL DEFAULT 'write'"
                )
            if "name" not in delegation_columns:
                connection.execute("ALTER TABLE delegations ADD COLUMN name TEXT")
            for column, definition in (
                ("token_usage_json", "TEXT"),
                ("token_usage_captured_at", "REAL"),
                ("token_usage_capture_event", "TEXT"),
                ("token_usage_artifact_path", "TEXT"),
                ("token_usage_error", "TEXT"),
                ("runtime_kind", "TEXT NOT NULL DEFAULT 'zellij'"),
                ("supervisor_pid", "INTEGER"),
                ("child_pid", "INTEGER"),
                ("output_log_path", "TEXT"),
                ("runtime_started_at", "REAL"),
                ("runtime_exited_at", "REAL"),
                ("runtime_exit_code", "INTEGER"),
            ):
                if column not in delegation_columns:
                    connection.execute(
                        f"ALTER TABLE delegations ADD COLUMN {column} {definition}"
                    )
            legacy_wake_rows = list(
                connection.execute(
                    "SELECT legacy.* FROM zellij_wake_targets AS legacy "
                    "WHERE NOT EXISTS (SELECT 1 FROM wake_targets AS current "
                    "WHERE current.session_id = legacy.session_id)"
                )
            )
            for row in legacy_wake_rows:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO wake_targets (
                        session_id, transport, endpoint_json, enabled, watcher_pid,
                        registered_at, updated_at, last_checked_at, last_wake_at,
                        last_error
                    ) VALUES (?, 'zellij', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["session_id"],
                        json.dumps(
                            {
                                "zellij_session": row["zellij_session"],
                                "pane_id": row["pane_id"],
                            },
                            sort_keys=True,
                        ),
                        row["enabled"],
                        row["watcher_pid"],
                        row["registered_at"],
                        row["updated_at"],
                        row["last_checked_at"],
                        row["last_wake_at"],
                        row["last_error"],
                    ),
                )
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS message_threads (
                    thread_id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    closed_at REAL
                );

                INSERT OR IGNORE INTO message_threads (
                    thread_id, created_at, updated_at, closed_at
                )
                SELECT thread_id, MIN(created_at), MAX(created_at), NULL
                FROM messages
                WHERE thread_id IS NOT NULL
                GROUP BY thread_id;

                CREATE INDEX IF NOT EXISTS messages_thread_idx
                    ON messages(thread_id, id);
                CREATE INDEX IF NOT EXISTS messages_reply_idx
                    ON messages(in_reply_to) WHERE in_reply_to IS NOT NULL;
                CREATE INDEX IF NOT EXISTS messages_actionable_recipient_idx
                    ON messages(recipient_session_id, classification, delivered_at);

                CREATE TABLE IF NOT EXISTS handoffs (
                    handoff_id TEXT PRIMARY KEY,
                    sender_session_id TEXT NOT NULL,
                    recipient_session_id TEXT NOT NULL,
                    source_bead_id TEXT,
                    target_bead_id TEXT,
                    scope_json TEXT NOT NULL,
                    patch_label TEXT NOT NULL,
                    validation_boundary TEXT NOT NULL,
                    validation_responsibility TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    notification_message_id INTEGER NOT NULL UNIQUE,
                    created_at REAL NOT NULL,
                    FOREIGN KEY(sender_session_id) REFERENCES sessions(session_id),
                    FOREIGN KEY(recipient_session_id) REFERENCES sessions(session_id),
                    FOREIGN KEY(thread_id) REFERENCES message_threads(thread_id),
                    FOREIGN KEY(notification_message_id) REFERENCES messages(id)
                );

                CREATE INDEX IF NOT EXISTS handoffs_sessions_idx
                    ON handoffs(sender_session_id, recipient_session_id, created_at);
                """
            )
            self._migrate_optional_bead_links(connection)

    @staticmethod
    def _migrate_optional_bead_links(connection: sqlite3.Connection) -> None:
        # SQLite cannot drop a NOT NULL constraint in place. Rebuild only legacy
        # tables, keeping all columns, rows, indexes, and triggers in one transaction.
        connection.execute("BEGIN IMMEDIATE")
        for table, columns in (
            ("delegations", ("bead_id",)),
            ("handoffs", ("source_bead_id", "target_bead_id")),
        ):
            metadata = list(connection.execute(f"PRAGMA table_info({table})"))
            if not any(row["name"] in columns and row["notnull"] for row in metadata):
                continue
            schema = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table,),
            ).fetchone()["sql"]
            for column in columns:
                schema = re.sub(
                    rf"\b{column}\s+TEXT\s+NOT\s+NULL\b",
                    f"{column} TEXT",
                    schema,
                    flags=re.IGNORECASE,
                )
            dependencies = list(connection.execute(
                "SELECT sql FROM sqlite_master WHERE tbl_name = ? "
                "AND type IN ('index', 'trigger') AND sql IS NOT NULL",
                (table,),
            ))
            replacement = f"{table}_optional_beads"
            connection.execute(f"CREATE TABLE {replacement} " + schema[schema.index("("):])
            fields = ", ".join(f'"{row["name"]}"' for row in metadata)
            connection.execute(
                f"INSERT INTO {replacement} ({fields}) SELECT {fields} FROM {table}"
            )
            connection.execute(f"DROP TABLE {table}")
            connection.execute(f"ALTER TABLE {replacement} RENAME TO {table}")
            for dependency in dependencies:
                connection.execute(dependency["sql"])

    def _session_presence(self, row: sqlite3.Row, now: float) -> str:
        if row["ended_at"] is not None:
            return "offline"
        if now - row["last_seen_at"] > self.stale_after_seconds:
            return "stale"
        return "online"

    def _row_to_session(
        self, row: sqlite3.Row, now: float | None = None
    ) -> dict[str, Any]:
        current = self.clock() if now is None else now
        ended_at = row["ended_at"]
        presence = self._session_presence(row, current)
        return {
            "session_id": row["session_id"],
            "client": row["client"],
            "cwd": row["cwd"],
            "name": row["name"],
            "presence": presence,
            "activity": row["activity"],
            "turn_active": bool(row["turn_active"]),
            "lease_mode": row["lease_mode"],
            "bead_id": row["bead_id"],
            "write_scope": _json_scopes(row["write_scope_json"]),
            "scope_required": row["scope_requested_at"] is not None,
            "scope_requested_at": _iso(row["scope_requested_at"]),
            "last_tool": _json_object(row["last_tool_json"]) if "last_tool_json" in row.keys() else None,
            "started_at": _iso(row["started_at"]),
            "last_seen_at": _iso(row["last_seen_at"]),
            "ended_at": _iso(ended_at),
        }

    def _row_to_delegation(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "delegation_id": row["delegation_id"],
            "parent_session_id": row["parent_session_id"],
            "child_session_id": row["child_session_id"],
            "client": row["client"],
            "cwd": row["cwd"],
            "bead_id": row["bead_id"],
            "write_scope": _json_scopes(row["write_scope_json"]),
            "instructions": row["instructions"],
            "name": row["name"],
            "status": row["status"],
            "zellij_session": row["zellij_session"],
            "pane_id": row["pane_id"],
            "mode": row["mode"],
            "lease_mode": row["lease_mode"],
            "bypass_hook_trust": bool(row["bypass_hook_trust"]),
            "model": row["model"],
            "reasoning_effort": row["reasoning_effort"],
            "created_at": _iso(row["created_at"]),
            "updated_at": _iso(row["updated_at"]),
            "completed_at": _iso(row["completed_at"]),
            "result_message": row["result_message"],
            "error": row["error"],
            "token_usage": _json_object(row["token_usage_json"]),
            "token_usage_captured_at": _iso(row["token_usage_captured_at"]),
            "token_usage_capture_event": row["token_usage_capture_event"],
            "token_usage_artifact_path": row["token_usage_artifact_path"],
            "token_usage_error": row["token_usage_error"],
            "runtime_kind": row["runtime_kind"],
            "supervisor_pid": row["supervisor_pid"],
            "child_pid": row["child_pid"],
            "output_log_path": row["output_log_path"],
            "runtime_started_at": _iso(row["runtime_started_at"]),
            "runtime_exited_at": _iso(row["runtime_exited_at"]),
            "runtime_exit_code": row["runtime_exit_code"],
        }

    def _row_to_message(
        self, row: sqlite3.Row, *, delivered_at: float | None = None
    ) -> dict[str, Any]:
        keys = set(row.keys())
        result = {
            "id": row["id"],
            "sender_session_id": row["sender_session_id"],
            "sender_name": row["sender_name"] if "sender_name" in keys else None,
            "sender_client": row["sender_client"] if "sender_client" in keys else None,
            "sender_bead_id": (
                row["sender_bead_id"] if "sender_bead_id" in keys else None
            ),
            "recipient_session_id": row["recipient_session_id"],
            "body": row["body"],
            "classification": row["classification"],
            "thread_id": row["thread_id"],
            "reply_required": bool(row["reply_required"]),
            "in_reply_to": row["in_reply_to"],
            "terminal": row["classification"] == "closure",
            "created_at": _iso(row["created_at"]),
            "delivered_at": _iso(
                row["delivered_at"] if row["delivered_at"] is not None else delivered_at
            ),
            "acknowledged_at": _iso(row["acknowledged_at"]),
        }
        if "context_lifecycle_json" in keys and row["context_lifecycle_json"] is not None:
            result["context_lifecycle"] = json.loads(row["context_lifecycle_json"])
        if "addressed_session_id" in keys and row["addressed_session_id"] is not None:
            # The sender addressed a former holder of the recipient's role.
            result["addressed_session_id"] = row["addressed_session_id"]
        return result

    def _insert_message(
        self,
        connection: sqlite3.Connection,
        *,
        sender_session_id: str,
        recipient_session_id: str,
        body: str,
        classification: str,
        thread_id: str,
        reply_required: bool,
        now: float,
        in_reply_to: int | None = None,
        context_lifecycle_json: str | None = None,
        route_former_holder: bool | None = None,
    ) -> tuple[sqlite3.Row, bool]:
        """Insert one message.

        A message to a conversation that formerly held a role goes to the
        role's current holder and records the original addressee. By default
        only messages that can wake a conversation are routed;
        route_former_holder=True also routes informational messages. A former
        holder whose role is vacant keeps the message but is never reopened or woken.
        """
        if classification not in MESSAGE_CLASSIFICATIONS:
            raise CoordinationError(
                f"Unknown message classification: {classification}."
            )
        if classification == "deferred" and reply_required:
            raise CoordinationError("Deferred messages cannot request a reply. Use --no-reply-required.")
        normalized_thread = thread_id.strip()
        if not normalized_thread:
            raise CoordinationError("Message thread ID must not be empty.")
        if route_former_holder is None:
            route_former_holder = classification in {"action_required", "deferred"}
        addressee = None
        former = None
        if route_former_holder and classification != "closure":
            from .workspace_roles import former_holder
            former = former_holder(connection, recipient_session_id)
        holder = former["holder_session_id"] if former else None
        if holder and holder != sender_session_id:
            addressee = recipient_session_id
            if sender_session_id == recipient_session_id:
                # A runtime notice addressed from a conversation to itself becomes the holder's own notice.
                sender_session_id = holder
            recipient_session_id = holder
            first = connection.execute(
                "SELECT sender_session_id, recipient_session_id FROM messages WHERE thread_id = ? ORDER BY id LIMIT 1",
                (normalized_thread,)).fetchone()
            if first is not None and {first[0], first[1]} != {sender_session_id, recipient_session_id}:
                # The exchange belongs to the former holder; continue it as a new exchange with the holder.
                # The suffix keeps the original prefix for event and review thread matching.
                normalized_thread = f"{normalized_thread}:holder:{holder}"
        connection.execute(
            """
            INSERT OR IGNORE INTO message_threads (
                thread_id, created_at, updated_at, closed_at
            ) VALUES (?, ?, ?, NULL)
            """,
            (normalized_thread, now, now),
        )
        thread = connection.execute(
            "SELECT * FROM message_threads WHERE thread_id = ?",
            (normalized_thread,),
        ).fetchone()
        assert thread is not None
        participant = connection.execute(
            """
            SELECT sender_session_id, recipient_session_id
            FROM messages
            WHERE thread_id = ?
            ORDER BY id
            LIMIT 1
            """,
            (normalized_thread,),
        ).fetchone()
        if participant is not None and not (
            (
                participant["sender_session_id"] == sender_session_id
                and participant["recipient_session_id"] == recipient_session_id
            )
            or (
                participant["sender_session_id"] == recipient_session_id
                and participant["recipient_session_id"] == sender_session_id
            )
        ):
            raise CoordinationError(
                f"Thread {normalized_thread} belongs to a different participant pair."
            )
        if classification == "closure" and thread["closed_at"] is not None:
            existing = connection.execute(
                """
                SELECT * FROM messages
                WHERE thread_id = ? AND classification = 'closure'
                ORDER BY id DESC LIMIT 1
                """,
                (normalized_thread,),
            ).fetchone()
            if existing is not None:
                # The participant-pair check above deliberately permits a
                # reverse-direction terminal reply in the same conversation.
                return existing, False
        if classification in {"action_required", "deferred"}:
            connection.execute(
                """
                UPDATE message_threads
                SET updated_at = ?, closed_at = NULL
                WHERE thread_id = ?
                """,
                (now, normalized_thread),
            )
        else:
            connection.execute(
                "UPDATE message_threads SET updated_at = ? WHERE thread_id = ?",
                (now, normalized_thread),
            )
        cursor = connection.execute(
            """
            INSERT INTO messages (
                sender_session_id, recipient_session_id, body, created_at,
                delivered_at, classification, thread_id, reply_required, in_reply_to, context_lifecycle_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sender_session_id,
                recipient_session_id,
                body,
                now,
                now if classification == "closure" else None,
                classification,
                normalized_thread,
                int(reply_required),
                in_reply_to,
                context_lifecycle_json,
            ),
        )
        if addressee is not None:
            connection.execute("INSERT INTO message_addressees (message_id, addressee_session_id, role_id) VALUES (?, ?, ?)",
                               (int(cursor.lastrowid), addressee, former["role_id"]))
        if classification == "action_required" and not (
            former is not None and addressee is None
        ) and connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'browser_sessions'"
        ).fetchone():
            # Routing new work reopens app UI placement atomically with message
            # insertion, even when a busy recipient consumes it before a wake
            # tick. Provider archival and Stop/failure state remain independent.
            # Re-reading, acknowledging or retrying delivery never repeats this.
            reopened = connection.execute("""UPDATE work_threads
                SET attention = 'now', snoozed_until = NULL, updated_at = ?
                WHERE thread_id = ? AND attention = 'archived'
                AND EXISTS (SELECT 1 FROM browser_sessions WHERE thread_id = ?)
                RETURNING pinned, quiet""",
                (now, recipient_session_id, recipient_session_id)).fetchone()
            if reopened is not None:
                before = {"attention": "archived", "pinned": bool(reopened["pinned"]), "quiet": bool(reopened["quiet"])}
                self.threads.record_state_change(connection, recipient_session_id, before,
                    origin=("system", "runtime", sender_session_id), reason="action_required_message")
        if classification == "closure":
            # Closure suppresses every older pending instruction in
            # this conversation before any wake or hook can observe it.
            connection.execute(
                """
                UPDATE messages
                SET delivered_at = ?, suppressed_at = ?
                WHERE thread_id = ?
                  AND classification IN ('action_required', 'deferred')
                  AND delivered_at IS NULL
                  AND id < ?
                """,
                (now, now, normalized_thread, int(cursor.lastrowid)),
            )
            connection.execute(
                """
                UPDATE message_threads
                SET updated_at = ?, closed_at = ?
                WHERE thread_id = ?
                """,
                (now, now, normalized_thread),
            )
        connection.execute("""UPDATE messages SET sender_turn_id = (
            SELECT t.turn_id FROM work_threads t JOIN sessions s ON s.session_id = t.thread_id
            WHERE t.thread_id = ? AND s.turn_active = 1) WHERE id = ?""",
            (sender_session_id, int(cursor.lastrowid)))
        row = connection.execute(
            "SELECT * FROM messages WHERE id = ?", (int(cursor.lastrowid),)
        ).fetchone()
        assert row is not None
        return row, True

    def _row_to_handoff(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "handoff_id": row["handoff_id"],
            "sender_session_id": row["sender_session_id"],
            "recipient_session_id": row["recipient_session_id"],
            "source_bead_id": row["source_bead_id"],
            "target_bead_id": row["target_bead_id"],
            "scope": _json_scopes(row["scope_json"]),
            "patch_label": row["patch_label"],
            "validation_boundary": row["validation_boundary"],
            "validation_responsibility": row["validation_responsibility"],
            "mode": row["mode"],
            "thread_id": row["thread_id"],
            "notification_message_id": row["notification_message_id"],
            "created_at": _iso(row["created_at"]),
        }

    def register(
        self,
        *,
        session_id: str,
        client: str,
        cwd: str,
        name: str | None = None,
        project_cwd: str | None = None,
        creation_title: str | None = None,
    ) -> dict[str, Any]:
        if not session_id.strip():
            raise CoordinationError("Session ID must not be empty.")
        if client not in CLIENTS:
            raise CoordinationError("Client must be claude, codex, antigravity, kimi, or muse.")
        repository = str(Path(cwd).resolve())
        now = self.clock()
        # Relative scopes belong to the repository where they were declared.
        # Hooks from nested repositories may refresh identity, but must not
        # silently move that ownership. end_work permits a new registration base.
        with self._connection() as connection:
            first = connection.execute("SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)).fetchone() is None
            connection.execute(
                """
                INSERT INTO sessions (
                    session_id, client, cwd, name, activity, bead_id,
                    write_scope_json, started_at, last_seen_at, ended_at
                ) VALUES (?, ?, ?, ?, 'idle', NULL, '[]', ?, ?, NULL)
                ON CONFLICT(session_id) DO UPDATE SET
                    client = excluded.client,
                    cwd = CASE WHEN sessions.write_scope_json != '[]'
                               THEN sessions.cwd ELSE excluded.cwd END,
                    name = COALESCE(excluded.name, sessions.name),
                    last_seen_at = excluded.last_seen_at,
                    ended_at = NULL
                """,
                (session_id, client, repository, name, now, now),
            )
        self.threads.ensure(session_id, project_cwd=project_cwd, creation_title=creation_title)
        if first and client == "codex":
            # A Codex subagent registers under its own thread. Record the
            # thread that spawned it, so it does not stand at the top level.
            try:
                from .native_subagent_index import NativeSubagentIndex
                NativeSubagentIndex(self).reconcile_registration(session_id)
            except Exception:
                logging.getLogger(__name__).warning("Could not look up the spawning Codex thread.", exc_info=True)
        from .launch_metrics import registered
        registered(self)
        return self.get_session(session_id)

    def get_session(self, session_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is not None:
                from .execution_state import read_many
                execution = read_many(self, connection, [session_id])[session_id]
        if row is None:
            raise CoordinationError(f"Session {session_id} is not registered.")
        return {**self._row_to_session(row), "execution": execution}

    def session_label(self, session_id: str, name: str | None = None, *, connection=None) -> str:
        """Use the saved conversation title in actionable blocker messages."""
        if connection is None:
            with self._connection() as db:
                return self.session_label(session_id, name, connection=db)
        row = connection.execute("SELECT title FROM work_threads WHERE thread_id = ?", (session_id,)).fetchone()
        for label in (row[0] if row else None, name):
            if label and label.strip().lower() not in {"new session", "new thread"}:
                return f"{label} ({session_id})"
        return session_id

    def touch(
        self,
        session_id: str,
        activity: str | None = None,
        *,
        turn_active: bool | None = None,
    ) -> dict[str, Any]:
        if activity is not None and activity not in ACTIVITIES:
            raise CoordinationError(f"Unknown activity: {activity}.")
        now = self.clock()
        updates = ["last_seen_at = ?", "ended_at = NULL"]
        values: list[Any] = [now]
        if activity is not None:
            updates.append("activity = ?")
            values.append(activity)
        if turn_active is not None:
            updates.append("turn_active = ?")
            values.append(int(turn_active))
        values.append(session_id)
        with self._connection() as connection:
            cursor = connection.execute(
                f"UPDATE sessions SET {', '.join(updates)} WHERE session_id = ?",
                values,
            )
            if cursor.rowcount != 1:
                raise CoordinationError(f"Session {session_id} is not registered.")
        return self.get_session(session_id)

    def record_tool(
        self, session_id: str, name: str, label: str = "", *, kind: str | None = None
    ) -> bool:
        """Remember a session's latest tool call so the overview can say what it is doing.

        Activity is best effort: an unknown session returns False and nothing raises.
        """
        if not isinstance(name, str) or not name.strip():
            return False
        record = {
            "name": name.strip()[:60],
            "kind": kind or tool_kind(name),
            "label": " ".join(str(label or "").split())[:200],
            "at": self.clock(),
        }
        with self.database_operation("store.record_tool", priority="background"), self._connection() as connection:
            cursor = connection.execute(
                "UPDATE sessions SET last_tool_json = ? WHERE session_id = ?",
                (json.dumps(record), session_id),
            )
            return cursor.rowcount == 1

    def _live_rows(self, connection: sqlite3.Connection, cwd: str) -> list[sqlite3.Row]:
        cutoff = self.clock() - self.stale_after_seconds
        return list(
            connection.execute(
                """
                SELECT * FROM sessions
                WHERE cwd = ? AND ended_at IS NULL AND last_seen_at >= ?
                """,
                (str(Path(cwd).resolve()), cutoff),
            )
        )

    @staticmethod
    def _row_has_active_work(row: sqlite3.Row) -> bool:
        return (
            bool(row["turn_active"])
            or row["activity"] in RELEVANT_ACTIVITIES
            or bool(_json_scopes(row["write_scope_json"]))
        )

    def scope_blocking_peers(self, session_id: str) -> list[dict[str, Any]]:
        """Return live peers that require an unscoped writer to coordinate."""
        with self._connection() as connection:
            current = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if current is None:
                raise CoordinationError(f"Session {session_id} is not registered.")
            if _json_scopes(current["write_scope_json"]):
                return []
            peers = [
                row
                for row in self._live_rows(connection, str(current["cwd"]))
                if row["session_id"] != session_id and self._row_has_active_work(row)
            ]
            if not peers:
                return []
            if current["scope_requested_at"] is not None:
                return [self._row_to_session(row) for row in peers]

            current_has_work = current["activity"] in RELEVANT_ACTIVITIES
            current_order = (current["started_at"], current["session_id"])
            blockers: list[sqlite3.Row] = []
            for peer in peers:
                peer_has_work = (
                    peer["activity"] in RELEVANT_ACTIVITIES
                    or bool(_json_scopes(peer["write_scope_json"]))
                )
                peer_order = (peer["started_at"], peer["session_id"])
                if peer_has_work or (not current_has_work and peer_order < current_order):
                    blockers.append(peer)
            return [self._row_to_session(row) for row in blockers]

    @staticmethod
    def _clear_scope_requirement_in_connection(
        connection: sqlite3.Connection, session_id: str, now: float
    ) -> None:
        connection.execute(
            "UPDATE sessions SET scope_requested_at = NULL WHERE session_id = ?",
            (session_id,),
        )
        connection.execute(
            """
            UPDATE messages
            SET delivered_at = COALESCE(delivered_at, ?),
                suppressed_at = COALESCE(suppressed_at, ?)
            WHERE recipient_session_id = ?
              AND classification = 'action_required'
              AND thread_id LIKE ?
              AND suppressed_at IS NULL
            """,
            (now, now, session_id, f"{SCOPE_REQUEST_THREAD_PREFIX}%"),
        )

    def clear_scope_requirement(self, session_id: str) -> dict[str, Any]:
        now = self.clock()
        self.get_session(session_id)
        with self._connection() as connection:
            self._clear_scope_requirement_in_connection(connection, session_id, now)
        return self.get_session(session_id)

    def request_scope_declarations(
        self, sender_session_id: str, peer_session_ids: Iterable[str]
    ) -> list[dict[str, Any]]:
        """Ask live, unscoped peers to declare scopes once per open request."""
        sender = self.get_session(sender_session_id)
        requested_ids = sorted(
            {peer_id for peer_id in peer_session_ids if peer_id != sender_session_id}
        )
        if not requested_ids:
            return []
        now = self.clock()
        inserted_messages: list[dict[str, Any]] = []
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            live_peers = {
                row["session_id"]: row
                for row in self._live_rows(connection, sender["cwd"])
                if row["session_id"] in requested_ids
            }
            for peer_id in requested_ids:
                peer = live_peers.get(peer_id)
                if peer is None or _json_scopes(peer["write_scope_json"]):
                    continue
                updated = connection.execute(
                    """
                    UPDATE sessions
                    SET scope_requested_at = ?
                    WHERE session_id = ? AND scope_requested_at IS NULL
                    """,
                    (now, peer_id),
                )
                if updated.rowcount != 1:
                    continue
                pair = sorted((sender_session_id, peer_id))
                thread_id = f"{SCOPE_REQUEST_THREAD_PREFIX}{pair[0]}:{pair[1]}"
                body = (
                    "Another live agent is ready to write in this repository. "
                    "Before your next write, declare the smallest current scope "
                    f"with agent-coord begin-work --session-id {peer_id} "
                    "--scope '<path-or-glob>'. A Beads issue is optional. If you "
                    "have no active work, end the session or run agent-coord "
                    f"end-work --session-id {peer_id}."
                )
                message_row, inserted = self._insert_message(
                    connection,
                    sender_session_id=sender_session_id,
                    recipient_session_id=peer_id,
                    body=body,
                    classification="action_required",
                    thread_id=thread_id,
                    reply_required=False,
                    now=now,
                )
                if inserted:
                    inserted_messages.append(self._row_to_message(message_row))
        return inserted_messages

    def _find_conflicts(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        cwd: str,
        bead_id: str | None,
        scopes: list[str],
    ) -> list[dict[str, Any]]:
        conflicts: list[dict[str, Any]] = []
        for row in self._live_rows(connection, cwd):
            if row["session_id"] == session_id:
                continue
            other_scopes = _json_scopes(row["write_scope_json"])
            overlaps = sorted(
                {
                    f"{left} ↔ {right}"
                    for left in scopes
                    for right in other_scopes
                    if scopes_overlap(left, right)
                }
            )
            same_bead = bead_id is not None and row["bead_id"] == bead_id
            if same_bead or overlaps:
                conflicts.append(
                    {
                        "session_id": row["session_id"],
                        "client": row["client"],
                        "name": self.session_label(row["session_id"], row["name"], connection=connection),
                        "activity": row["activity"],
                        "bead_id": row["bead_id"],
                        "write_scope": other_scopes,
                        "same_bead": same_bead,
                        "overlaps": overlaps,
                    }
                )
        return conflicts

    def begin_work(
        self,
        *,
        session_id: str,
        scopes: Iterable[str],
        bead_id: str | None = None,
        activity: str = "implementing",
        lease_mode: str = "write",
    ) -> dict[str, Any]:
        if activity not in {"planning", "implementing", "validating"}:
            raise CoordinationError(
                "Work activity must be planning, implementing, or validating."
            )
        normalized_bead = bead_id.strip() if bead_id is not None else None
        if bead_id is not None and not normalized_bead:
            raise CoordinationError("Bead ID must not be empty when supplied.")
        if lease_mode not in LEASE_MODES:
            raise CoordinationError("Lease mode must be write or validation.")
        if lease_mode == "validation":
            activity = "validating"
        session = self.get_session(session_id)
        normalized = sorted(
            {normalize_scope(scope, session["cwd"]) for scope in scopes}
        )
        if not normalized:
            raise CoordinationError("At least one repository scope is required.")
        now = self.clock()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current_row = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            assert current_row is not None
            delegated_rows = list(
                connection.execute(
                    """
                    SELECT * FROM delegations
                    WHERE child_session_id = ? AND status = 'attached'
                    """,
                    (session_id,),
                )
            )
            if len(delegated_rows) > 1:
                raise CoordinationError(
                    f"Session {session_id} has more than one attached delegation."
                )
            if delegated_rows:
                delegated = delegated_rows[0]
                delegated_scopes = _json_scopes(delegated["write_scope_json"])
                if normalized_bead != delegated["bead_id"]:
                    if delegated["bead_id"] is None:
                        raise CoordinationError(
                            f"Delegation {delegated['delegation_id']} does not use a Bead."
                        )
                    raise CoordinationError(
                        f"Delegation {delegated['delegation_id']} requires Bead "
                        f"{delegated['bead_id']}."
                    )
                if normalized != delegated_scopes:
                    raise CoordinationError(
                        f"Delegation {delegated['delegation_id']} requires its exact scopes."
                    )
                if lease_mode != delegated["lease_mode"]:
                    raise CoordinationError(
                        f"Delegation {delegated['delegation_id']} requires "
                        f"lease mode {delegated['lease_mode']}."
                    )
            if current_row["scope_requested_at"] is None:
                requested_predecessors = [
                    row
                    for row in self._live_rows(connection, session["cwd"])
                    if row["session_id"] != session_id
                    and row["scope_requested_at"] is not None
                    and not _json_scopes(row["write_scope_json"])
                ]
                if requested_predecessors:
                    owners = ", ".join(
                        self.session_label(row["session_id"], row["name"], connection=connection)
                        for row in requested_predecessors
                    )
                    raise CoordinationError(
                        "Wait for the requested incumbent scope declaration(s) "
                        f"before declaring newcomer work: {owners}."
                    )
            conflicts = self._find_conflicts(
                connection,
                session_id=session_id,
                cwd=session["cwd"],
                bead_id=normalized_bead,
                scopes=normalized,
            )
            if conflicts:
                raise ConflictError(conflicts)
            self._clear_scope_requirement_in_connection(connection, session_id, now)
            connection.execute(
                """
                UPDATE sessions
                SET bead_id = ?, write_scope_json = ?, activity = ?,
                    lease_mode = ?, last_seen_at = ?, ended_at = NULL
                WHERE session_id = ?
                """,
                (
                    normalized_bead,
                    json.dumps(normalized),
                    activity,
                    lease_mode,
                    now,
                    session_id,
                ),
            )
            self.threads.record_scope(connection, session_id, normalized, session["cwd"])
        if lease_mode == "write":
            from .launch_metrics import record_action
            record_action(self, "write_scope")
        return self.get_session(session_id)

    def check_conflicts(self, session_id: str) -> list[dict[str, Any]]:
        session = self.get_session(session_id)
        if not session["write_scope"]:
            return []
        with self._connection() as connection:
            return self._find_conflicts(
                connection,
                session_id=session_id,
                cwd=session["cwd"],
                bead_id=session["bead_id"],
                scopes=session["write_scope"],
            )

    def end_work(self, session_id: str) -> dict[str, Any]:
        now = self.clock()
        with self._connection() as connection:
            self._clear_scope_requirement_in_connection(connection, session_id, now)
            cursor = connection.execute(
                """
                UPDATE sessions
                SET bead_id = NULL, write_scope_json = '[]', activity = 'idle',
                    lease_mode = 'write', last_seen_at = ?
                WHERE session_id = ?
                """,
                (now, session_id),
            )
            if cursor.rowcount != 1:
                raise CoordinationError(f"Session {session_id} is not registered.")
        return self.get_session(session_id)

    def handoff_work(
        self,
        *,
        sender_session_id: str,
        recipient_session_id: str,
        patch_label: str,
        validation_boundary: str,
        validation_responsibility: str,
        mode: str,
        target_bead_id: str | None = None,
        scopes: Iterable[str] | None = None,
        handoff_id: str | None = None,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        if sender_session_id == recipient_session_id:
            raise CoordinationError("A work declaration cannot be handed to itself.")
        if mode not in LEASE_MODES:
            raise CoordinationError("Handoff mode must be write or validation.")
        audit_fields = {
            "patch label": patch_label,
            "validation boundary": validation_boundary,
            "validation responsibility": validation_responsibility,
        }
        for label, value in audit_fields.items():
            if not value.strip():
                raise CoordinationError(f"Handoff {label} must not be empty.")
        identifier = handoff_id.strip() if handoff_id is not None else str(uuid.uuid4())
        if not identifier:
            raise CoordinationError("Handoff ID must not be empty.")
        notification_thread = (
            thread_id.strip() if thread_id is not None else f"handoff:{identifier}"
        )
        if not notification_thread:
            raise CoordinationError("Handoff thread ID must not be empty.")
        now = self.clock()
        cutoff = now - self.stale_after_seconds
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            sender_row = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (sender_session_id,),
            ).fetchone()
            recipient_row = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?",
                (recipient_session_id,),
            ).fetchone()
            if sender_row is None:
                raise CoordinationError(
                    f"Session {sender_session_id} is not registered."
                )
            if recipient_row is None:
                raise CoordinationError(
                    f"Session {recipient_session_id} is not registered."
                )
            if (
                sender_row["ended_at"] is not None
                or sender_row["last_seen_at"] < cutoff
            ):
                raise CoordinationError(
                    f"Sender session {sender_session_id} must be online."
                )
            sender_scopes = _json_scopes(sender_row["write_scope_json"])
            if not sender_scopes:
                raise CoordinationError("The sender declaration has no scopes.")
            requested_scopes = sender_scopes
            if scopes is not None:
                requested_scopes = sorted(
                    {
                        normalize_scope(scope, sender_row["cwd"])
                        for scope in scopes
                    }
                )
                if requested_scopes != sorted(sender_scopes):
                    raise CoordinationError(
                        "Partial scope handoffs are not supported; hand off the "
                        "whole declaration with its exact scopes."
                    )
            if recipient_row["cwd"] != sender_row["cwd"]:
                raise CoordinationError(
                    "Handoff recipient must be registered in the same repository."
                )
            if (
                recipient_row["ended_at"] is not None
                or recipient_row["last_seen_at"] < cutoff
            ):
                raise CoordinationError(
                    f"Recipient session {recipient_session_id} must be online."
                )
            if (
                recipient_row["activity"] != "idle"
                or bool(recipient_row["turn_active"])
                or recipient_row["bead_id"] is not None
                or _json_scopes(recipient_row["write_scope_json"])
            ):
                raise CoordinationError(
                    f"Recipient session {recipient_session_id} must be idle and "
                    "have no work declaration."
                )
            source_bead_id = sender_row["bead_id"]
            target = (
                source_bead_id
                if target_bead_id is None
                else target_bead_id.strip()
            )
            if target_bead_id is not None and not target:
                raise CoordinationError("Target Bead ID must not be empty.")

            connection.execute(
                """
                UPDATE sessions
                SET bead_id = NULL, write_scope_json = '[]', activity = 'idle',
                    lease_mode = 'write', last_seen_at = ?
                WHERE session_id = ?
                """,
                (now, sender_session_id),
            )
            conflicts = self._find_conflicts(
                connection,
                session_id=recipient_session_id,
                cwd=str(sender_row["cwd"]),
                bead_id=target,
                scopes=requested_scopes,
            )
            if conflicts:
                raise ConflictError(conflicts)
            recipient_activity = "validating" if mode == "validation" else "implementing"
            connection.execute(
                """
                UPDATE sessions
                SET bead_id = ?, write_scope_json = ?, activity = ?,
                    lease_mode = ?, last_seen_at = ?, ended_at = NULL
                WHERE session_id = ?
                """,
                (
                    target,
                    json.dumps(requested_scopes),
                    recipient_activity,
                    mode,
                    now,
                    recipient_session_id,
                ),
            )
            self.threads.record_scope(connection, recipient_session_id, requested_scopes, recipient_row["cwd"])
            bead_context = ""
            if source_bead_id is not None:
                bead_context = f"Bead: {source_bead_id} to {target}. "
            elif target is not None:
                bead_context = f"Bead: {target}. "
            notification_body = (
                f"Handoff {identifier}: patch {patch_label.strip()} transferred "
                f"from {sender_session_id} to {recipient_session_id} in {mode} mode. "
                f"{bead_context}Validation boundary: "
                f"{validation_boundary.strip()}. Validation responsibility: "
                f"{validation_responsibility.strip()}."
            )
            message_row, inserted = self._insert_message(
                connection,
                sender_session_id=sender_session_id,
                recipient_session_id=recipient_session_id,
                body=notification_body,
                classification="action_required",
                thread_id=notification_thread,
                reply_required=False,
                now=now,
            )
            if not inserted:
                raise CoordinationError(
                    f"Handoff thread {notification_thread} is already closed."
                )
            connection.execute(
                """
                INSERT INTO handoffs (
                    handoff_id, sender_session_id, recipient_session_id,
                    source_bead_id, target_bead_id, scope_json, patch_label,
                    validation_boundary, validation_responsibility, mode,
                    thread_id, notification_message_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    identifier,
                    sender_session_id,
                    recipient_session_id,
                    source_bead_id,
                    target,
                    json.dumps(requested_scopes),
                    patch_label.strip(),
                    validation_boundary.strip(),
                    validation_responsibility.strip(),
                    mode,
                    notification_thread,
                    message_row["id"],
                    now,
                ),
            )
            handoff_row = connection.execute(
                "SELECT * FROM handoffs WHERE handoff_id = ?", (identifier,)
            ).fetchone()
            updated_sender = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (sender_session_id,)
            ).fetchone()
            updated_recipient = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (recipient_session_id,)
            ).fetchone()
            assert handoff_row is not None
            assert updated_sender is not None
            assert updated_recipient is not None
            result = self._row_to_handoff(handoff_row)
            result["sender"] = self._row_to_session(updated_sender, now)
            result["recipient"] = self._row_to_session(updated_recipient, now)
            result["notification"] = self._row_to_message(message_row)
            return result

    def get_handoff(self, handoff_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)
            ).fetchone()
        if row is None:
            raise CoordinationError(f"Handoff {handoff_id} does not exist.")
        return self._row_to_handoff(row)

    def end_session(self, session_id: str) -> dict[str, Any]:
        now = self.clock()
        with self._connection() as connection:
            self._clear_scope_requirement_in_connection(connection, session_id, now)
            cursor = connection.execute(
                """
                UPDATE sessions
                SET activity = 'idle', turn_active = 0,
                    last_seen_at = ?, ended_at = ?
                WHERE session_id = ?
                """,
                (now, now, session_id),
            )
            if cursor.rowcount != 1:
                raise CoordinationError(f"Session {session_id} is not registered.")
            # Succession decides later whether this end is a retirement.
            from .supervision import record_retirement
            record_retirement(connection, session_id, now)
            # An ended session keeps no pause for a submission that no longer waits.
            from .thread_inventory import release_settled_delivery_pause
            release_settled_delivery_pause(connection, session_id)
        return self.get_session(session_id)

    def list_sessions(
        self,
        *,
        cwd: str | None = None,
        relevant_only: bool = False,
        include_offline: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if cwd is not None:
            clauses.append("cwd = ?")
            values.append(str(Path(cwd).resolve()))
        if not include_offline:
            clauses.append("ended_at IS NULL")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connection() as connection:
            rows = list(
                connection.execute(
                    f"SELECT * FROM sessions{where} ORDER BY last_seen_at DESC",
                    values,
                )
            )
            from .execution_state import read_many
            executions = read_many(self, connection, [row["session_id"] for row in rows])
        sessions = [{**self._row_to_session(row), "execution": executions[row["session_id"]]} for row in rows]
        if relevant_only:
            sessions = [
                session
                for session in sessions
                if session["bead_id"] is not None
                or session["activity"] in RELEVANT_ACTIVITIES
                or session["turn_active"]
                or session["write_scope"]
            ]
        return sessions

    def proposed_work_conflicts(
        self,
        *,
        cwd: str,
        bead_id: str | None = None,
        scopes: Iterable[str],
        exclude_session_id: str = "",
    ) -> list[dict[str, Any]]:
        repository = str(Path(cwd).resolve())
        normalized = sorted({normalize_scope(scope, repository) for scope in scopes})
        if not normalized:
            raise CoordinationError("At least one write scope is required.")
        with self._connection() as connection:
            return self._find_conflicts(
                connection,
                session_id=exclude_session_id,
                cwd=repository,
                bead_id=bead_id,
                scopes=normalized,
            )

    def create_delegation(
        self,
        *,
        parent_session_id: str,
        cwd: str,
        bead_id: str | None = None,
        scopes: Iterable[str],
        instructions: str,
        mode: str,
        lease_mode: str = "write",
        bypass_hook_trust: bool = False,
        model: str | None = None,
        reasoning_effort: str | None = None,
        client: str = "codex",
        runtime_kind: str = "managed-pty",
        name: str | None = None,
        delegation_id: str | None = None,
    ) -> dict[str, Any]:
        self.get_session(parent_session_id)
        repository = str(Path(cwd).resolve())
        normalized_bead = bead_id.strip() if bead_id is not None else None
        if bead_id is not None and not normalized_bead:
            raise CoordinationError("Delegated Bead ID must not be empty when supplied.")
        normalized = sorted(
            {normalize_scope(scope, repository) for scope in scopes}
        )
        if not normalized:
            raise CoordinationError("At least one delegated scope is required.")
        if not instructions.strip():
            raise CoordinationError("Delegated instructions must not be empty.")
        if client not in {"claude", "codex"}:
            raise CoordinationError("Delegated client must be claude or codex.")
        if runtime_kind not in {"managed-pty", "zellij"}:
            raise CoordinationError(
                "Delegation runtime must be managed-pty or zellij."
            )
        normalized_name = name.strip() if name is not None else None
        if name is not None and not normalized_name:
            raise CoordinationError("Delegation name must not be empty.")
        client_label = "Claude Code" if client == "claude" else "Codex"
        if bypass_hook_trust and client != "codex":
            raise CoordinationError("Hook-trust bypass is only supported for Codex.")
        if mode not in {"reviewed", "yolo"}:
            raise CoordinationError("Delegation mode must be reviewed or yolo.")
        if lease_mode not in LEASE_MODES:
            raise CoordinationError("Delegation lease mode must be write or validation.")
        if lease_mode == "validation" and mode == "yolo":
            raise CoordinationError("Validation-only delegation cannot use yolo mode.")
        normalized_model = model.strip() if model is not None else None
        if model is not None and not normalized_model:
            raise CoordinationError(f"{client_label} model must not be empty.")
        normalized_reasoning_effort = (
            reasoning_effort.strip() if reasoning_effort is not None else None
        )
        if reasoning_effort is not None and not normalized_reasoning_effort:
            raise CoordinationError(f"{client_label} effort must not be empty.")

        identifier = delegation_id or str(uuid.uuid4())
        now = self.clock()
        try:
            with self._connection() as connection:
                connection.execute(
                    """
                    INSERT INTO delegations (
                        delegation_id, parent_session_id, child_session_id,
                        client, cwd, bead_id, write_scope_json, instructions, name,
                        status, zellij_session, pane_id, mode, lease_mode,
                        bypass_hook_trust, model, reasoning_effort, runtime_kind,
                        created_at, updated_at, completed_at, result_message, error
                    ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, 'launching', NULL,
                              NULL, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL)
                    """,
                    (
                        identifier,
                        parent_session_id,
                        client,
                        repository,
                        normalized_bead,
                        json.dumps(normalized),
                        instructions.strip(),
                        normalized_name,
                        mode,
                        lease_mode,
                        int(bypass_hook_trust),
                        normalized_model,
                        normalized_reasoning_effort,
                        runtime_kind,
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            with self._connection() as connection:
                active = connection.execute(
                    """
                    SELECT delegation_id FROM delegations
                    WHERE cwd = ? AND bead_id = ?
                      AND status IN ('launching', 'launched', 'attached')
                    """,
                    (repository, normalized_bead),
                ).fetchone()
            if active is not None:
                raise CoordinationError(
                    f"Bead {bead_id} already has active delegation "
                    f"{active['delegation_id']}."
                ) from exc
            raise
        return self.get_delegation(identifier)

    def get_delegation(self, delegation_id: str) -> dict[str, Any]:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM delegations WHERE delegation_id = ?",
                (delegation_id,),
            ).fetchone()
        if row is None:
            raise CoordinationError(f"Delegation {delegation_id} does not exist.")
        return self._row_to_delegation(row)

    def list_delegations(
        self,
        *,
        parent_session_id: str | None = None,
        include_terminal: bool = True,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if parent_session_id is not None:
            self.get_session(parent_session_id)
            clauses.append("parent_session_id = ?")
            values.append(parent_session_id)
        if not include_terminal:
            clauses.append("status IN ('launching', 'launched', 'attached')")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connection() as connection:
            rows = list(
                connection.execute(
                    f"SELECT * FROM delegations{where} ORDER BY created_at DESC",
                    values,
                )
            )
        return [self._row_to_delegation(row) for row in rows]

    def mark_delegation_launched(
        self,
        delegation_id: str,
        *,
        runtime_kind: str = "zellij",
        supervisor_pid: int | None = None,
        output_log_path: str | None = None,
        zellij_session: str | None = None,
        pane_id: str | None = None,
    ) -> dict[str, Any]:
        if runtime_kind not in {"managed-pty", "zellij"}:
            raise CoordinationError(
                "Delegation runtime must be managed-pty or zellij."
            )
        if runtime_kind == "zellij" and (not zellij_session or not pane_id):
            raise CoordinationError(
                "Zellij delegation launch requires a session and pane ID."
            )
        if supervisor_pid is not None and supervisor_pid <= 0:
            raise CoordinationError("Supervisor PID must be positive.")
        now = self.clock()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE delegations
                SET status = CASE
                        WHEN status = 'launching' THEN 'launched'
                        ELSE status
                    END,
                    runtime_kind = ?, supervisor_pid = ?, output_log_path = ?,
                    runtime_started_at = COALESCE(runtime_started_at, ?),
                    zellij_session = ?, pane_id = ?, updated_at = ?
                WHERE delegation_id = ?
                  AND status IN (
                      'launching', 'launched', 'attached', 'completed', 'failed'
                  )
                """,
                (
                    runtime_kind,
                    supervisor_pid,
                    output_log_path,
                    now,
                    zellij_session,
                    pane_id,
                    now,
                    delegation_id,
                ),
            )
            if cursor.rowcount != 1:
                raise CoordinationError(
                    f"Delegation {delegation_id} cannot be marked launched."
                )
        return self.get_delegation(delegation_id)

    def set_delegation_child_process(
        self,
        delegation_id: str,
        *,
        supervisor_pid: int,
        child_pid: int,
        output_log_path: str,
    ) -> dict[str, Any]:
        if supervisor_pid <= 0 or child_pid <= 0:
            raise CoordinationError("Managed PTY process IDs must be positive.")
        if not output_log_path.strip():
            raise CoordinationError("Managed PTY output log path must not be empty.")
        now = self.clock()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE delegations
                SET runtime_kind = 'managed-pty', supervisor_pid = ?, child_pid = ?,
                    output_log_path = ?, runtime_started_at = COALESCE(
                        runtime_started_at, ?
                    ), updated_at = ?
                WHERE delegation_id = ?
                  AND status IN (
                      'launching', 'launched', 'attached', 'completed', 'failed'
                  )
                """,
                (
                    supervisor_pid,
                    child_pid,
                    output_log_path.strip(),
                    now,
                    now,
                    delegation_id,
                ),
            )
            if cursor.rowcount != 1:
                raise CoordinationError(
                    f"Delegation {delegation_id} cannot record a managed PTY process."
                )
        return self.get_delegation(delegation_id)

    def record_delegation_runtime_exit(
        self,
        delegation_id: str,
        *,
        exit_code: int,
    ) -> dict[str, Any]:
        now = self.clock()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM delegations WHERE delegation_id = ?",
                (delegation_id,),
            ).fetchone()
            if row is None:
                raise CoordinationError(
                    f"Delegation {delegation_id} does not exist."
                )
            active = row["status"] in {"launching", "launched", "attached"}
            if active:
                reason = (
                    "Managed PTY child exited with status "
                    f"{exit_code} before reporting a terminal result."
                )
                connection.execute(
                    """
                    UPDATE delegations
                    SET status = 'failed', result_message = ?, error = ?,
                        runtime_exited_at = ?, runtime_exit_code = ?,
                        updated_at = ?, completed_at = ?
                    WHERE delegation_id = ?
                    """,
                    (reason, reason, now, exit_code, now, now, delegation_id),
                )
                sender_id = row["child_session_id"] or row["parent_session_id"]
                self._insert_message(
                    connection,
                    sender_session_id=sender_id,
                    recipient_session_id=row["parent_session_id"],
                    body=(
                        f"{_delegation_label(row)} failed: {reason}"
                    ),
                    classification="action_required",
                    thread_id=f"delegation:{delegation_id}",
                    reply_required=True,
                    now=now,
                )
            else:
                connection.execute(
                    """
                    UPDATE delegations
                    SET runtime_exited_at = COALESCE(runtime_exited_at, ?),
                        runtime_exit_code = COALESCE(runtime_exit_code, ?),
                        updated_at = ?
                    WHERE delegation_id = ?
                    """,
                    (now, exit_code, now, delegation_id),
                )
        return self.get_delegation(delegation_id)

    def fail_delegation_launch(
        self, delegation_id: str, error: str
    ) -> dict[str, Any]:
        now = self.clock()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE delegations
                SET status = 'failed', error = ?, result_message = ?,
                    updated_at = ?, completed_at = ?
                WHERE delegation_id = ? AND status = 'launching'
                """,
                (error.strip(), error.strip(), now, now, delegation_id),
            )
            if cursor.rowcount != 1:
                raise CoordinationError(
                    f"Delegation {delegation_id} is no longer launching."
                )
        return self.get_delegation(delegation_id)

    def cancel_delegation(
        self,
        delegation_id: str,
        *,
        parent_session_id: str,
        reason: str,
    ) -> dict[str, Any]:
        if not reason.strip():
            raise CoordinationError("Delegation cancellation reason must not be empty.")
        now = self.clock()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM delegations WHERE delegation_id = ?",
                (delegation_id,),
            ).fetchone()
            if row is None:
                raise CoordinationError(
                    f"Delegation {delegation_id} does not exist."
                )
            if row["parent_session_id"] != parent_session_id:
                raise CoordinationError(
                    f"Session {parent_session_id} is not the parent of delegation "
                    f"{delegation_id}."
                )
            if row["status"] in {"completed", "failed"}:
                raise CoordinationError(
                    f"Delegation {delegation_id} is already {row['status']}."
                )
            connection.execute(
                """
                UPDATE delegations
                SET status = 'failed', result_message = ?, error = ?,
                    updated_at = ?, completed_at = ?
                WHERE delegation_id = ?
                """,
                (reason.strip(), reason.strip(), now, now, delegation_id),
            )
        return self.get_delegation(delegation_id)

    def attach_delegation(
        self, delegation_id: str, child_session_id: str
    ) -> dict[str, Any]:
        child = self.get_session(child_session_id)
        now = self.clock()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM delegations WHERE delegation_id = ?",
                (delegation_id,),
            ).fetchone()
            if row is None:
                raise CoordinationError(
                    f"Delegation {delegation_id} does not exist."
                )
            if child["cwd"] != row["cwd"]:
                raise CoordinationError(
                    f"Delegation {delegation_id} targets {row['cwd']}, but session "
                    f"{child_session_id} registered in {child['cwd']}."
                )
            if child["client"] != row["client"]:
                raise CoordinationError(
                    f"Delegation {delegation_id} targets {row['client']}, but session "
                    f"{child_session_id} registered as {child['client']}."
                )
            attached = row["child_session_id"]
            if attached is not None and attached != child_session_id:
                raise CoordinationError(
                    f"Delegation {delegation_id} is already attached to session "
                    f"{attached}."
                )
            if row["status"] in {"completed", "failed"}:
                if attached == child_session_id:
                    return self._row_to_delegation(row)
                raise CoordinationError(
                    f"Delegation {delegation_id} is already {row['status']}."
                )
            if row["status"] not in {"launching", "launched", "attached"}:
                raise CoordinationError(
                    f"Delegation {delegation_id} cannot attach from status "
                    f"{row['status']}."
                )
            connection.execute(
                """
                UPDATE delegations
                SET child_session_id = ?, status = 'attached', updated_at = ?
                WHERE delegation_id = ?
                """,
                (child_session_id, now, delegation_id),
            )
            if attached is None:
                self.threads.organization.inherit_group(connection, child_session_id, row["parent_session_id"])
                self.threads.workspace_projects.inherit(connection, child_session_id, row["parent_session_id"])
        return self.get_delegation(delegation_id)

    def record_delegation_token_usage(
        self,
        delegation_id: str,
        *,
        child_session_id: str,
        usage: dict[str, Any] | None,
        capture_event: str,
        artifact_path: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        if capture_event not in {"Stop", "SessionEnd"}:
            raise CoordinationError(
                "Token usage capture event must be Stop or SessionEnd."
            )
        if usage is None and not (error and error.strip()):
            raise CoordinationError("Token usage capture requires usage or an error.")
        encoded = json.dumps(usage, sort_keys=True) if usage is not None else None
        normalized_error = error.strip() if error and error.strip() else None
        now = self.clock()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM delegations WHERE delegation_id = ?",
                (delegation_id,),
            ).fetchone()
            if row is None:
                raise CoordinationError(
                    f"Delegation {delegation_id} does not exist."
                )
            if row["child_session_id"] != child_session_id:
                raise CoordinationError(
                    f"Session {child_session_id} is not attached to delegation "
                    f"{delegation_id}."
                )
            if row["status"] not in {"completed", "failed"}:
                raise CoordinationError(
                    f"Delegation {delegation_id} is not terminal."
                )
            if row["token_usage_json"] is not None:
                return self._row_to_delegation(row)
            if encoded is None:
                connection.execute(
                    """
                    UPDATE delegations
                    SET token_usage_capture_event = ?, token_usage_error = ?,
                        updated_at = ?
                    WHERE delegation_id = ? AND token_usage_json IS NULL
                    """,
                    (capture_event, normalized_error, now, delegation_id),
                )
            else:
                connection.execute(
                    """
                    UPDATE delegations
                    SET token_usage_json = ?, token_usage_captured_at = ?,
                        token_usage_capture_event = ?,
                        token_usage_artifact_path = ?, token_usage_error = ?,
                        updated_at = ?
                    WHERE delegation_id = ? AND token_usage_json IS NULL
                    """,
                    (
                        encoded,
                        now,
                        capture_event,
                        artifact_path,
                        normalized_error,
                        now,
                        delegation_id,
                    ),
                )
        return self.get_delegation(delegation_id)

    def finish_delegation(
        self,
        delegation_id: str,
        *,
        child_session_id: str,
        outcome: str,
        message: str,
    ) -> dict[str, Any]:
        if outcome not in {"completed", "failed"}:
            raise CoordinationError(
                "Delegation outcome must be completed or failed."
            )
        if not message.strip():
            raise CoordinationError("Delegation result message must not be empty.")
        now = self.clock()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM delegations WHERE delegation_id = ?",
                (delegation_id,),
            ).fetchone()
            if row is None:
                raise CoordinationError(
                    f"Delegation {delegation_id} does not exist."
                )
            if row["child_session_id"] != child_session_id:
                raise CoordinationError(
                    f"Session {child_session_id} is not attached to delegation "
                    f"{delegation_id}."
                )
            if row["status"] in {"completed", "failed"}:
                if row["status"] == outcome and row["result_message"] == message.strip():
                    return self._row_to_delegation(row)
                raise CoordinationError(
                    f"Delegation {delegation_id} is already {row['status']}."
                )
            if row["status"] != "attached":
                raise CoordinationError(
                    f"Delegation {delegation_id} is not attached."
                )
            connection.execute(
                """
                UPDATE delegations
                SET status = ?, result_message = ?, error = ?,
                    updated_at = ?, completed_at = ?
                WHERE delegation_id = ?
                """,
                (
                    outcome,
                    message.strip(),
                    message.strip() if outcome == "failed" else None,
                    now,
                    now,
                    delegation_id,
                ),
            )
            notification = (
                f"{_delegation_label(row)} {outcome}: {message.strip()}"
            )
            self._insert_message(
                connection,
                sender_session_id=child_session_id,
                recipient_session_id=row["parent_session_id"],
                body=notification,
                classification="action_required",
                thread_id=f"delegation:{delegation_id}",
                reply_required=True,
                now=now,
            )
        return self.get_delegation(delegation_id)

    def fail_active_delegations_for_child(
        self, child_session_id: str, reason: str
    ) -> list[dict[str, Any]]:
        if not reason.strip():
            raise CoordinationError("Delegation failure reason must not be empty.")
        now = self.clock()
        failed_ids: list[str] = []
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = list(
                connection.execute(
                    """
                    SELECT * FROM delegations
                    WHERE child_session_id = ?
                      AND status IN ('launching', 'launched', 'attached')
                    """,
                    (child_session_id,),
                )
            )
            for row in rows:
                connection.execute(
                    """
                    UPDATE delegations
                    SET status = 'failed', result_message = ?, error = ?,
                        updated_at = ?, completed_at = ?
                    WHERE delegation_id = ?
                    """,
                    (reason.strip(), reason.strip(), now, now, row["delegation_id"]),
                )
                notification = (
                    f"{_delegation_label(row)} failed: {reason.strip()}"
                )
                self._insert_message(
                    connection,
                    sender_session_id=child_session_id,
                    recipient_session_id=row["parent_session_id"],
                    body=notification,
                    classification="action_required",
                    thread_id=f"delegation:{row['delegation_id']}",
                    reply_required=True,
                    now=now,
                )
                failed_ids.append(row["delegation_id"])
        return [self.get_delegation(identifier) for identifier in failed_ids]

    def register_wake_target(
        self,
        *,
        session_id: str,
        transport: str,
        endpoint: dict[str, Any],
        watcher_pid: int | None = None,
    ) -> dict[str, Any]:
        self.get_session(session_id)
        normalized_transport = transport.strip()
        if normalized_transport not in WAKE_TRANSPORTS:
            supported = ", ".join(sorted(WAKE_TRANSPORTS))
            raise CoordinationError(
                f"Unsupported wake transport {normalized_transport or '<empty>'!r}; "
                f"expected one of: {supported}."
            )
        if not endpoint:
            raise CoordinationError("Wake endpoint must not be empty.")
        if watcher_pid is not None and watcher_pid <= 0:
            raise CoordinationError("Wake watcher PID must be positive.")
        now = self.clock()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO wake_targets (
                    session_id, transport, endpoint_json, enabled, watcher_pid,
                    registered_at, updated_at
                ) VALUES (?, ?, ?, 1, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    transport = excluded.transport,
                    endpoint_json = excluded.endpoint_json,
                    enabled = 1,
                    watcher_pid = COALESCE(excluded.watcher_pid, watcher_pid),
                    updated_at = excluded.updated_at,
                    last_error = NULL
                """,
                (
                    session_id,
                    normalized_transport,
                    json.dumps(endpoint, sort_keys=True),
                    watcher_pid,
                    now,
                    now,
                ),
            )
        return self.get_wake_target(session_id)

    def get_wake_target(self, session_id: str) -> dict[str, Any]:
        self.get_session(session_id)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM wake_targets WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            attempts = list(
                connection.execute(
                    """
                    SELECT message_id, attempted_at, outcome, detail
                    FROM message_wake_attempts
                    WHERE session_id = ?
                    ORDER BY message_id DESC
                    LIMIT 20
                    """,
                    (session_id,),
                )
            )
        if row is None:
            raise CoordinationError(
                f"Session {session_id} has no wake registration."
            )
        return {
            "session_id": row["session_id"],
            "transport": row["transport"],
            "endpoint": _json_object(row["endpoint_json"]),
            "enabled": bool(row["enabled"]),
            "watcher_pid": row["watcher_pid"],
            "registered_at": _iso(row["registered_at"]),
            "updated_at": _iso(row["updated_at"]),
            "last_checked_at": _iso(row["last_checked_at"]),
            "last_wake_at": _iso(row["last_wake_at"]),
            "last_error": row["last_error"],
            "recent_attempts": [
                {
                    "message_id": attempt["message_id"],
                    "attempted_at": _iso(attempt["attempted_at"]),
                    "outcome": attempt["outcome"],
                    "detail": attempt["detail"],
                }
                for attempt in attempts
            ],
        }

    def disable_wake(self, session_id: str) -> dict[str, Any] | None:
        self.get_session(session_id)
        now = self.clock()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE wake_targets
                SET enabled = 0, watcher_pid = NULL, updated_at = ?
                WHERE session_id = ?
                """,
                (now, session_id),
            )
        if cursor.rowcount == 0:
            return None
        return self.get_wake_target(session_id)

    def set_wake_watcher_pid(
        self, session_id: str, watcher_pid: int | None
    ) -> dict[str, Any]:
        if watcher_pid is not None and watcher_pid <= 0:
            raise CoordinationError("Wake watcher PID must be positive.")
        now = self.clock()
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE wake_targets
                SET watcher_pid = ?, updated_at = ?
                WHERE session_id = ? AND enabled = 1
                """,
                (watcher_pid, now, session_id),
            )
        if cursor.rowcount != 1:
            raise CoordinationError(
                f"Session {session_id} has no enabled wake registration."
            )
        return self.get_wake_target(session_id)

    def clear_wake_watcher_pid(self, session_id: str, watcher_pid: int) -> None:
        now = self.clock()
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE wake_targets
                SET watcher_pid = NULL, updated_at = ?
                WHERE session_id = ? AND watcher_pid = ?
                """,
                (now, session_id, watcher_pid),
            )

    def record_wake_check(
        self,
        session_id: str,
        *,
        error: str | None = None,
        woke: bool = False,
    ) -> None:
        now = self.clock()
        with self._connection() as connection:
            connection.execute(
                """
                UPDATE wake_targets
                SET last_checked_at = ?, last_wake_at = CASE
                        WHEN ? THEN ? ELSE last_wake_at END,
                    last_error = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (now, int(woke), now, error, now, session_id),
            )

    def register_zellij_wake(
        self,
        *,
        session_id: str,
        zellij_session: str,
        pane_id: str,
        watcher_pid: int | None = None,
    ) -> dict[str, Any]:
        self.get_session(session_id)
        if not zellij_session.strip():
            raise CoordinationError("Zellij session name must not be empty.")
        if not pane_id.strip():
            raise CoordinationError("Zellij pane ID must not be empty.")
        self.register_wake_target(
            session_id=session_id,
            transport="zellij",
            endpoint={
                "zellij_session": zellij_session.strip(),
                "pane_id": pane_id.strip(),
            },
            watcher_pid=watcher_pid,
        )
        return self.get_zellij_wake(session_id)

    def get_zellij_wake(self, session_id: str) -> dict[str, Any]:
        self.get_session(session_id)
        try:
            target = self.get_wake_target(session_id)
        except CoordinationError as exc:
            raise CoordinationError(
                f"Session {session_id} has no Zellij wake registration."
            ) from exc
        if target["transport"] != "zellij":
            raise CoordinationError(
                f"Session {session_id} has no Zellij wake registration."
            )
        endpoint = target["endpoint"] or {}
        return {
            **target,
            "zellij_session": endpoint.get("zellij_session"),
            "pane_id": endpoint.get("pane_id"),
        }

    def disable_zellij_wake(self, session_id: str) -> dict[str, Any] | None:
        try:
            target = self.get_wake_target(session_id)
        except CoordinationError:
            return None
        if target["transport"] != "zellij":
            return None
        disabled = self.disable_wake(session_id)
        if disabled is None:
            return None
        return self.get_zellij_wake(session_id)

    def set_zellij_watcher_pid(
        self, session_id: str, watcher_pid: int | None
    ) -> dict[str, Any]:
        try:
            self.set_wake_watcher_pid(session_id, watcher_pid)
        except CoordinationError as exc:
            raise CoordinationError(
                f"Session {session_id} has no enabled Zellij wake registration."
            ) from exc
        return self.get_zellij_wake(session_id)

    def clear_zellij_watcher_pid(self, session_id: str, watcher_pid: int) -> None:
        self.clear_wake_watcher_pid(session_id, watcher_pid)

    def record_zellij_check(
        self,
        session_id: str,
        *,
        error: str | None = None,
        woke: bool = False,
    ) -> None:
        self.record_wake_check(session_id, error=error, woke=woke)

    def pending_wake_message_ids(self, session_id: str) -> list[int]:
        self.get_session(session_id)
        with self._connection() as connection:
            rows = list(
                connection.execute(
                    """
                    SELECT messages.id
                    FROM messages
                    LEFT JOIN message_wake_attempts
                        ON message_wake_attempts.message_id = messages.id
                       AND message_wake_attempts.outcome IN ('claimed', 'sent')
                    WHERE messages.recipient_session_id = ?
                      AND messages.delivered_at IS NULL
                      AND messages.classification = 'action_required'
                      AND message_wake_attempts.message_id IS NULL
                    ORDER BY messages.id
                    """,
                    (session_id,),
                )
            )
        return [int(row["id"]) for row in rows]

    def claim_wake_messages(
        self, session_id: str, message_ids: Iterable[int]
    ) -> list[int]:
        requested = sorted({int(message_id) for message_id in message_ids})
        if not requested:
            return []
        now = self.clock()
        claimed: list[int] = []
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            session = connection.execute(
                """
                SELECT activity, turn_active, ended_at
                FROM sessions WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
            target = connection.execute(
                """
                SELECT enabled FROM wake_targets WHERE session_id = ?
                """,
                (session_id,),
            ).fetchone()
            if (
                session is None
                or session["ended_at"] is not None
                or bool(session["turn_active"])
                or session["activity"] not in WAKEABLE_ACTIVITIES
                or target is None
                or not bool(target["enabled"])
            ):
                return []
            from .workspace_roles import former_holder
            if former_holder(connection, session_id):
                return []  # A former role holder is never woken; new work goes to the current holder.
            for message_id in requested:
                cursor = connection.execute(
                    """
                    UPDATE message_wake_attempts
                    SET attempted_at = ?, outcome = 'claimed', detail = NULL
                    WHERE message_id = ? AND session_id = ?
                      AND outcome = 'failed'
                      AND EXISTS (
                          SELECT 1 FROM messages
                          WHERE messages.id = message_wake_attempts.message_id
                            AND messages.recipient_session_id = ?
                            AND messages.delivered_at IS NULL
                            AND messages.classification = 'action_required'
                      )
                    """,
                    (now, message_id, session_id, session_id),
                )
                if cursor.rowcount == 1:
                    claimed.append(message_id)
                    continue
                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO message_wake_attempts (
                        message_id, session_id, attempted_at, outcome, detail
                    )
                    SELECT id, recipient_session_id, ?, 'claimed', NULL
                    FROM messages
                    WHERE id = ? AND recipient_session_id = ?
                      AND delivered_at IS NULL
                      AND classification = 'action_required'
                    """,
                    (now, message_id, session_id),
                )
                if cursor.rowcount == 1:
                    claimed.append(message_id)
        return claimed

    def complete_wake_attempts(
        self,
        session_id: str,
        message_ids: Iterable[int],
        *,
        outcome: str,
        detail: str | None = None,
    ) -> None:
        if outcome not in {"sent", "failed"}:
            raise CoordinationError("Wake outcome must be sent or failed.")
        ids = sorted({int(message_id) for message_id in message_ids})
        with self._connection() as connection:
            connection.executemany(
                """
                UPDATE message_wake_attempts
                SET outcome = ?, detail = ?
                WHERE message_id = ? AND session_id = ? AND outcome = 'claimed'
                """,
                [(outcome, detail, message_id, session_id) for message_id in ids],
            )

    def _guard_message(self, connection, sender, recipient, classification):
        from .sidecars import guard_message
        guard_message(connection, sender, recipient)
        if classification in {"action_required", "deferred"}:
            from .supervision import effective_supervisor, retired_supervisor
            from .role_succession import unavailable
            if unavailable(connection, recipient):
                raise CoordinationError("Conversation unavailable during or after role succession. Look up the current holder.")
            if retired_supervisor(connection, sender, recipient):
                supervisor = effective_supervisor(connection, recipient)
                raise CoordinationError(
                    f"{recipient} is now supervised by {supervisor}; send through the current supervisor."
                )

    @staticmethod
    def _message_destination(connection, sender, recipient, classification):
        """The session a sent message reaches; refuse a wake that only a former role holder could receive."""
        from .workspace_roles import former_holder
        former = former_holder(connection, recipient) if classification != "closure" else None
        if former is None:
            return recipient
        holder, role = former["holder_session_id"], former["name"]
        if holder and holder != sender:
            return holder
        if classification == "informational":
            return recipient  # Kept on record for the former holder; it never wakes a conversation.
        if holder is None:
            raise CoordinationError(
                f"{recipient} no longer holds the {role} role, and the role is vacant. The message was not sent "
                "and the former holder was not woken. Ask the user or a role-holding session to appoint a holder "
                f"(agent-coord role appoint --name {json.dumps(role)}), then send to the holder, or send it "
                "with --classification informational to leave it on record without waking anyone.")
        raise CoordinationError(
            f"{recipient} formerly held the {role} role, which you now hold. A former holder is not woken; "
            "the message was not sent. Send it with --classification informational to leave it on record.")

    @staticmethod
    def _role_redirect(connection, message):
        """Describe a message delivered to a role's current holder instead of its former holder."""
        row = connection.execute("""SELECT a.addressee_session_id, a.role_id, r.name AS role
            FROM message_addressees a LEFT JOIN workspace_roles r ON r.role_id = a.role_id
            WHERE a.message_id = ?""", (message["id"],)).fetchone() if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'workspace_roles'").fetchone() else None
        if row is None:
            return None
        titled = connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'work_threads'").fetchone()

        def named(session):
            title = connection.execute("SELECT title FROM work_threads WHERE thread_id = ?",
                                       (session,)).fetchone() if titled else None
            return f"{session} ({title[0]})" if title and title[0] else session
        role, holder = row["role"] or row["role_id"], message["recipient_session_id"]
        return {"addressed_session_id": row["addressee_session_id"], "role_id": row["role_id"], "role": row["role"],
                "delivered_to_session_id": holder,
                "notice": (f"{named(row['addressee_session_id'])} no longer holds the {role} role and was not woken. "
                           f"The message went to the role's current holder, {named(holder)}. Address the current "
                           "holder directly; agent-coord role list shows each role's holder.")}

    @staticmethod
    def _message_request(db, sender, request_id, operation, arguments):
        if request_id is None:
            return None
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
            raise CoordinationError("Request ID must be a nonempty string of at most 200 characters.")
        previous = db.execute("SELECT * FROM message_requests WHERE sender_session_id=? AND request_id=?",
                              (sender, request_id)).fetchone()
        if previous is None:
            return None
        if previous['operation'] != operation or previous['arguments_json'] != arguments:
            raise CoordinationError("Request ID was already used with different message arguments.")
        return db.execute("SELECT * FROM messages WHERE id=?", (previous['message_id'],)).fetchone()

    @staticmethod
    def _save_message_request(db, sender, request_id, operation, arguments, message_id):
        if request_id is not None:
            db.execute("INSERT INTO message_requests VALUES (?, ?, ?, ?, ?)",
                       (sender, request_id, operation, arguments, message_id))

    def send_message(
        self,
        *,
        sender_session_id: str,
        body: str,
        recipient_session_id: str | None = None,
        recipient_bead_id: str | None = None,
        classification: str = "action_required",
        thread_id: str | None = None,
        reply_required: bool | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if bool(recipient_session_id) == bool(recipient_bead_id):
            raise CoordinationError("Specify exactly one recipient session or bead.")
        if not body.strip():
            raise CoordinationError("Message body must not be empty.")
        if classification not in MESSAGE_CLASSIFICATIONS:
            raise CoordinationError(
                f"Unknown message classification: {classification}."
            )
        if reply_required is not None and not isinstance(reply_required, bool):
            raise CoordinationError("Message reply_required must be a boolean.")
        arguments = json.dumps([recipient_session_id, recipient_bead_id, body.strip(), classification,
                                thread_id, reply_required], ensure_ascii=False)
        # A completed request remains retryable after the original recipient goes offline.
        with self.reading(), self._connection() as db:
            previous = self._message_request(db, sender_session_id, request_id, "send", arguments)
            redirect = self._role_redirect(db, previous) if previous is not None else None
        if previous is not None:
            result = {**self._row_to_message(previous), "idempotent": True, "request_id": request_id}
            return {**result, "role_redirect": redirect} if redirect else result
        sender = self.get_session(sender_session_id)
        recipient: dict[str, Any]
        if recipient_session_id:
            recipient = self.get_session(recipient_session_id)
        else:
            candidates = [
                session
                for session in self.list_sessions(cwd=sender["cwd"])
                if session["bead_id"] == recipient_bead_id
                and session["presence"] == "online"
            ]
            if not candidates:
                raise CoordinationError(
                    f"No live session declares bead {recipient_bead_id}."
                )
            if len(candidates) > 1:
                raise AmbiguousTargetError(str(recipient_bead_id), candidates)
            recipient = candidates[0]
        now = self.clock()
        normalized_thread = thread_id.strip() if thread_id is not None else None
        if thread_id is not None and not normalized_thread:
            raise CoordinationError("Message thread ID must not be empty.")
        normalized_thread = normalized_thread or f"message:{uuid.uuid4()}"
        should_reply = (
            classification == "action_required"
            if reply_required is None
            else reply_required
        )
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = self._message_request(connection, sender_session_id, request_id, "send", arguments)
            if previous is not None:
                result = {**self._row_to_message(previous), "idempotent": True, "request_id": request_id}
                redirect = self._role_redirect(connection, previous)
                return {**result, "role_redirect": redirect} if redirect else result
            destination = self._message_destination(connection, sender_session_id, recipient["session_id"], classification)
            self._guard_message(connection, sender_session_id, destination, classification)
            row, inserted = self._insert_message(
                connection,
                sender_session_id=sender_session_id,
                recipient_session_id=recipient["session_id"],
                body=body.strip(),
                classification=classification,
                thread_id=normalized_thread,
                reply_required=should_reply,
                now=now,
                route_former_holder=True,
            )
            self._save_message_request(connection, sender_session_id, request_id, "send", arguments, row['id'])
            redirect = self._role_redirect(connection, row)
            if redirect:
                recipient = dict(connection.execute("SELECT session_id, name, bead_id FROM sessions WHERE session_id = ?",
                                                    (row["recipient_session_id"],)).fetchone())
        result = self._row_to_message(row)
        result.update(
            {
                "request_id": request_id,
                "recipient_name": recipient["name"],
                "recipient_bead_id": recipient["bead_id"],
                "idempotent": not inserted,
            }
        )
        if redirect:
            result["role_redirect"] = redirect
        notice = self.recipient_wake_notice(recipient["session_id"])
        if notice:
            result["recipient_wake"] = notice
        return result

    def recipient_wake_notice(self, recipient_session_id: str) -> dict[str, Any] | None:
        """Describe a paused automatic wake, so a sender knows its message will wait.

        A queued message cannot wake an app agent whose wake is paused. Without
        this notice, a sender cannot tell that send from an ordinary delivery.
        """
        with self.reading(), self._connection() as connection:
            if not connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'browser_inbox_wake'").fetchone():
                return None
            found = connection.execute(
                "SELECT * FROM browser_inbox_wake WHERE thread_id = ? AND paused = 1",
                (recipient_session_id,)).fetchone()
        if found is None:
            return None
        # Older wake tables predate the pause kind and time columns.
        row = {key: found[key] for key in found.keys()}
        kind = row.get("pause_kind") or "unknown"
        if kind in {"failure", "released"}:
            guidance = ("The recipient's last turn failed or was stopped, so its automatic wake is paused. "
                        "This message is queued and will not wake it. Its supervisor must recover it with "
                        "agent-coord thread resume, or hand its scope to another worker.")
        elif row.get("wake_message_id"):
            guidance = (f"The recipient's inbox is paused at message #{row['wake_message_id']}. "
                        "Its supervisor can inspect the failure and run "
                        f"agent-coord thread resume --session-id {recipient_session_id} "
                        f"--expected-message-id {row['wake_message_id']} --wait 30.")
        elif kind == "stop":
            guidance = ("The user stopped the recipient. This message is queued until the user continues "
                        "that conversation.")
        else:
            guidance = ("The recipient's automatic wake is paused. This message is queued and will not wake it "
                        "until the pause is cleared.")
        return {"paused": True, "kind": kind, "reason": row.get("error"), "paused_at": row.get("paused_at"),
                "guidance": guidance}

    def reply_message(
        self, *, sender_session_id: str, message_id: int, body: str, request_id: str | None = None
    ) -> dict[str, Any]:
        """Atomically answer one request without another reply obligation."""
        from .context_lifecycle import reply_snapshot
        from .supervision import passing_from, report_recipient
        if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0:
            raise CoordinationError("Reply message ID must be a positive integer.")
        if not body.strip():
            raise CoordinationError("Message body must not be empty.")
        self.get_session(sender_session_id)
        arguments = json.dumps([message_id, body.strip()], ensure_ascii=False)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = self._message_request(connection, sender_session_id, request_id, "reply", arguments)
            if previous is not None:
                result = {**self._row_to_message(previous), "idempotent": True, "request_id": request_id}
                redirect = self._role_redirect(connection, previous)
                return {**result, "role_redirect": redirect} if redirect else result
            original = connection.execute(
                "SELECT m.*, t.closed_at, s.name AS recipient_name, s.bead_id AS recipient_bead_id "
                "FROM messages m JOIN message_threads t ON t.thread_id = m.thread_id "
                "JOIN sessions s ON s.session_id = m.sender_session_id WHERE m.id = ?",
                (message_id,),
            ).fetchone()
            if original is None:
                raise CoordinationError(f"Unknown message: {message_id}.")
            if original["recipient_session_id"] != sender_session_id:
                raise CoordinationError(f"Only the recipient of message {message_id} can reply to it.")
            if original["closed_at"] is not None or original["suppressed_at"] is not None or original["classification"] == "closure":
                raise CoordinationError("Cannot reply to a closed or superseded exchange. Use send with an explicit reply choice for new work.")
            if not original["reply_required"]:
                raise CoordinationError(f"Message {message_id} does not request a reply. Use send with an explicit reply choice for new work.")
            now = self.clock()
            recipient_id = report_recipient(connection, sender_session_id, original["sender_session_id"])
            if recipient_id == original["sender_session_id"]:
                from .role_succession import reply_destination
                recipient_id = reply_destination(connection, message_id, recipient_id)
            if connection.execute("SELECT 1 FROM sessions WHERE session_id = ?", (recipient_id,)).fetchone() is None:
                raise CoordinationError(f"Session {recipient_id} is not registered.")
            # A report to a closed supervisor whose agents are passing on stays on
            # record without waking or reopening that conversation.
            classification = ("informational" if passing_from(connection, recipient_id, sender_session_id)
                              else "action_required")
            from .workspace_roles import former_holder
            former = former_holder(connection, recipient_id)
            if former and former["holder_session_id"] == sender_session_id:
                # A holder answering its predecessor settles the request without waking it.
                classification = "informational"
            destination = self._message_destination(connection, sender_session_id, recipient_id, classification)
            self._guard_message(connection, sender_session_id, destination, classification)
            # A successor was not a participant in the original exchange.
            # Keep that pair immutable; in_reply_to preserves assignment ancestry
            # while this new exchange addresses the worker and current supervisor.
            thread_id = (original["thread_id"] if recipient_id == original["sender_session_id"]
                         else f"message:{uuid.uuid4()}")
            row, _ = self._insert_message(
                connection,
                sender_session_id=sender_session_id,
                recipient_session_id=recipient_id,
                body=body.strip(),
                classification=classification,
                thread_id=thread_id,
                reply_required=False,
                in_reply_to=message_id,
                context_lifecycle_json=reply_snapshot(connection, sender_session_id, message_id),
                now=now,
                route_former_holder=True,
            )
            self._save_message_request(connection, sender_session_id, request_id, "reply", arguments, row['id'])
            connection.execute("UPDATE messages SET delivered_at = COALESCE(delivered_at, ?) WHERE id = ?",
                               (now, message_id))
            redirect = self._role_redirect(connection, row)
            recipient_id = row["recipient_session_id"]
            recipient = connection.execute("SELECT name, bead_id FROM sessions WHERE session_id = ?", (recipient_id,)).fetchone()
        result = self._row_to_message(row)
        result.update(
            recipient_name=recipient["name"],
            recipient_bead_id=recipient["bead_id"],
            idempotent=False, request_id=request_id,
        )
        if redirect:
            result["role_redirect"] = redirect
        notice = self.recipient_wake_notice(recipient_id)
        if notice:
            result["recipient_wake"] = notice
        return result

    def inbox(
        self,
        session_id: str,
        *,
        include_delivered: bool = False,
        mark_delivered: bool = True,
        unread_only: bool = False,
        classifications: Iterable[str] | None = None,
        wait_started_at: float | None = None,
        wait_after_message_id: int | None = None,
    ) -> list[dict[str, Any]]:
        self.get_session(session_id)
        if include_delivered and unread_only:
            raise CoordinationError("Unread inbox cannot be combined with all history.")
        if (wait_started_at is None) != (wait_after_message_id is None):
            raise CoordinationError("Inbox wait cursor is incomplete.")
        if wait_started_at is not None and (include_delivered or unread_only):
            raise CoordinationError(
                "Inbox wait cursor cannot be combined with delivered history."
            )
        clauses = ["messages.recipient_session_id = ?"]
        values: list[Any] = [session_id]
        if unread_only:
            clauses.append("messages.delivered_at IS NULL AND messages.suppressed_at IS NULL")
        elif not include_delivered:
            if wait_started_at is None:
                clauses.append("messages.delivered_at IS NULL")
            else:
                clauses.append(
                    """
                    (
                        messages.delivered_at IS NULL
                        OR (
                            messages.suppressed_at IS NULL
                            AND (
                                messages.id > ?
                                OR messages.delivered_at > ?
                            )
                        )
                    )
                    """
                )
                values.extend([wait_after_message_id, wait_started_at])
        normalized_classifications = (
            sorted(set(classifications)) if classifications is not None else []
        )
        unknown = set(normalized_classifications) - MESSAGE_CLASSIFICATIONS
        if unknown:
            raise CoordinationError(
                "Unknown message classification(s): " + ", ".join(sorted(unknown))
            )
        if normalized_classifications:
            placeholders = ", ".join("?" for _ in normalized_classifications)
            clauses.append(f"messages.classification IN ({placeholders})")
            values.extend(normalized_classifications)
        where = " AND ".join(clauses)
        now = self.clock()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            from .sidecars import discard_stale_messages
            discard_stale_messages(connection, session_id, now)
            rows = list(
                connection.execute(
                    f"""
                    SELECT messages.*, sessions.name AS sender_name,
                           sessions.client AS sender_client,
                           sessions.bead_id AS sender_bead_id,
                           (SELECT addressee_session_id FROM message_addressees
                            WHERE message_id = messages.id) AS addressed_session_id
                    FROM messages
                    JOIN sessions ON sessions.session_id = messages.sender_session_id
                    WHERE {where}
                    ORDER BY messages.id
                    """,
                    values,
                )
            )
            if mark_delivered and rows:
                connection.executemany(
                    """
                    UPDATE messages
                    SET recipient_turn_id = CASE WHEN delivered_at IS NULL THEN (
                        SELECT t.turn_id FROM work_threads t JOIN sessions s ON s.session_id = t.thread_id
                        WHERE t.thread_id = messages.recipient_session_id AND s.turn_active = 1
                    ) ELSE recipient_turn_id END,
                        delivered_at = COALESCE(delivered_at, ?)
                    WHERE id = ?
                    """,
                    [(now, row["id"]) for row in rows],
                )
        return [
            self._row_to_message(row, delivered_at=now if mark_delivered else None)
            for row in rows
        ]

    def inbox_wait(
        self,
        session_id: str,
        *,
        timeout_seconds: float | None = None,
        include_delivered: bool = False,
        mark_delivered: bool = True,
        classifications: Iterable[str] | None = None,
        poll_interval_seconds: float = DEFAULT_INBOX_POLL_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> list[dict[str, Any]]:
        if include_delivered:
            raise CoordinationError(
                "--wait cannot be combined with --all: previously delivered "
                "messages would make the blocking call return immediately."
            )
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise CoordinationError("--timeout must be a positive number of seconds.")
        self.get_session(session_id)
        wait_started_at = self.clock()
        deadline = (
            None if timeout_seconds is None else wait_started_at + timeout_seconds
        )
        # Hooks and explicit inbox readers share delivery state. Keep a cursor so
        # a message that another path delivers while this call sleeps still ends
        # the wait, without replaying delivered history from before it started.
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT COALESCE(MAX(id), 0) AS latest_message_id
                FROM messages
                WHERE recipient_session_id = ?
                """,
                (session_id,),
            ).fetchone()
        assert row is not None
        wait_after_message_id = int(row["latest_message_id"])
        while True:
            self.touch(session_id)
            messages = self.inbox(
                session_id,
                include_delivered=False,
                mark_delivered=mark_delivered,
                classifications=classifications,
                wait_started_at=wait_started_at,
                wait_after_message_id=wait_after_message_id,
            )
            if messages:
                return messages
            if deadline is None:
                sleep(poll_interval_seconds)
                continue
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise InboxTimeoutError(session_id, timeout_seconds)
            sleep(min(poll_interval_seconds, remaining))

    def record_message_retrieval(self, session_id: str, message_id: int) -> dict[str, Any]:
        """Runtime receipt for a full body returned by an owned API operation."""
        now = self.clock()
        with self._connection() as db:
            cursor = db.execute("UPDATE messages SET delivered_at=COALESCE(delivered_at, ?) WHERE id=? AND recipient_session_id=?",
                                (now, message_id, session_id))
            if cursor.rowcount != 1:
                raise CoordinationError(f"Message {message_id} is not addressed to session {session_id}.")
            row = db.execute("SELECT delivered_at FROM messages WHERE id=?", (message_id,)).fetchone()
        return {"id": message_id, "recipient_session_id": session_id, "delivered_at": _iso(row['delivered_at'])}

    def acknowledge(self, session_id: str, message_id: int) -> dict[str, Any]:
        """Legacy client compatibility only; manual receipts cannot discard work."""
        return {"status": "obsolete", "id": message_id, "recipient_session_id": session_id}

    def acknowledge_all_unread(self, session_id: str) -> dict[str, Any]:
        """Legacy client compatibility only; delivery is runtime-owned."""
        return {"status": "obsolete", "session_id": session_id}
