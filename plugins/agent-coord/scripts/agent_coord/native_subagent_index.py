"""Ribbon Field's record of provider-native subagents.

A provider (Codex, Claude Code, Antigravity) can spawn subagents of its own.
Their conversations exist only in the provider's files, and the user cannot
address them: the spawning conversation does. This index places each one
under its parent thread, keeps it out of the top-level thread list, follows
its lifecycle, and reads its transcript for display.

The provider stores are read outside any write scope. Each subagent is one
ordinary external thread (an ended ``sessions`` row and a ``work_threads`` row
without a ``browser_sessions`` row) plus one ``native_subagents`` row naming
its parent.
A Codex subagent that registers itself through the CLI already has the thread
rows; the index adds only the parent. The store creates the table when it
initializes its database.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from . import native_subagents as readers
from .store import CoordinationError

_LOGGER = logging.getLogger(__name__)

PROVIDERS = ("codex", "claude", "antigravity")
# A Codex subagent is identified by its own thread; the others need a namespace.
THREAD_PREFIXES = {"claude": "claude-subagent-", "antigravity": "antigravity-subagent-"}
STATES = ("working", "finished")
TITLE_CHARACTERS = 80
TASK_CHARACTERS = 2000
# A periodic synchronization considers parents that were active this recently,
# and Codex subagents this recent. Opening a parent's family considers all of it.
RECENT_SECONDS = 14 * 86400
# Repeated requests for one family within this interval share one read.
FAMILY_INTERVAL_SECONDS = 5.0

# The recorded fields a thread's payload shows.
DISPLAYED = ("parent_thread_id", "name", "role", "state", "exited")

SCHEMA = """
CREATE TABLE IF NOT EXISTS native_subagents (
    thread_id TEXT PRIMARY KEY,
    parent_thread_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    native_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    role TEXT,
    task TEXT NOT NULL DEFAULT '',
    transcript_path TEXT,
    state TEXT NOT NULL,
    exited INTEGER NOT NULL DEFAULT 0,
    created_at REAL,
    updated_at REAL,
    observed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS native_subagents_parent_idx ON native_subagents(parent_thread_id);
"""


# Tool calls by which a provider starts, or waits for, a subagent of its own.
SPAWNING_TOOLS = frozenset({"task", "agent", "invoke_subagent", "spawn_agent", "wait_agent", "close_agent"})


def spawns_subagent(item) -> bool:
    """Whether a conversation item is a provider's call to one of its own subagents."""
    if not isinstance(item, dict):
        return False
    if item.get("type") == "collabAgentToolCall":
        return True
    tool = item.get("tool") or item.get("name")
    return isinstance(tool, str) and tool.casefold() in SPAWNING_TOOLS


def thread_identity(provider: str, parent_native_id: str, native_id: str) -> str:
    """The Ribbon Field thread that stands for one provider-native subagent."""
    if provider == "codex":
        return native_id
    if provider == "claude":
        return THREAD_PREFIXES["claude"] + parent_native_id + "-" + native_id
    return THREAD_PREFIXES[provider] + native_id


def ensure_schema(db) -> None:
    db.executescript(SCHEMA)


def _indexed(db) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='native_subagents'").fetchone() is not None


def records(db, *, indexed=None) -> dict[str, dict]:
    """Every indexed subagent's display fields, by thread."""
    if not (_indexed(db) if indexed is None else indexed):
        return {}
    return {row["thread_id"]: {"parent_thread_id": row["parent_thread_id"], "provider": row["provider"],
                               "name": row["name"], "role": row["role"], "state": row["state"],
                               "exited": bool(row["exited"])}
            for row in db.execute("SELECT thread_id, parent_thread_id, provider, name, role, state, exited FROM native_subagents")}


def parents(db) -> dict[str, str]:
    """Subagent thread to the thread that spawned it."""
    if not _indexed(db):
        return {}
    return {row[0]: row[1] for row in db.execute("SELECT thread_id, parent_thread_id FROM native_subagents")}


def display(record: dict | None) -> dict | None:
    """The ``native_subagent`` field of a thread payload."""
    if record is None:
        return None
    return {"provider": record["provider"], "name": record["name"], "role": record["role"],
            "state": record["state"], "exited": record["exited"], "parent_thread_id": record["parent_thread_id"]}


def _title(subagent) -> str:
    """The provider's name for the subagent; the first line of its task otherwise."""
    task = "" if subagent.provider == "codex" else subagent.task or ""
    line = (subagent.name or "").strip() or next((part.strip() for part in task.splitlines() if part.strip()), "")
    if len(line) > TITLE_CHARACTERS:
        line = line[:TITLE_CHARACTERS - 1].rstrip() + "…"
    return line or subagent.role or "Subagent"


class NativeSubagentIndex:
    def __init__(self, store, *, changed=None, clock=None):
        self.store = store
        # Called with the parent threads whose subagents changed.
        self.changed = changed or (lambda parents: None)
        self.changed_parents: set[str] = set()
        self.clock = clock or store.clock
        self.lock = threading.Lock()  # One synchronization at a time.
        self.family_reads: dict[str, float] = {}

    # ---- Reading the providers ---------------------------------------------------------

    def _known(self, only=None) -> dict[str, dict]:
        """Threads that can have spawned a subagent: provider, native identifier and placement."""
        with self.store.reading(), self.store._connection() as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            natives = {}
            if "claude_sessions" in tables and "native_id" in {row[1] for row in db.execute("PRAGMA table_info(claude_sessions)")}:
                natives.update({("claude", row[0]): row[1] for row in db.execute(
                    "SELECT thread_id, native_id FROM claude_sessions WHERE native_id IS NOT NULL")})
            if "antigravity_sessions" in tables:
                columns = {row[1] for row in db.execute("PRAGMA table_info(antigravity_sessions)")}
                native = "COALESCE(native_session_id, native_id)" if "native_session_id" in columns else "native_id"
                natives.update({("antigravity", row[0]): row[1] for row in db.execute(
                    f"SELECT thread_id, {native} FROM antigravity_sessions")})
            query = """SELECT t.thread_id, s.client, s.cwd, s.last_seen_at, t.attention, t.updated_at
                       FROM work_threads t JOIN sessions s ON s.session_id = t.thread_id
                       WHERE s.client IN ('codex', 'claude', 'antigravity')"""
            rows = db.execute(query).fetchall()
            indexed = {row[0]: row[1] for row in db.execute("SELECT thread_id, native_id FROM native_subagents")}
        known = {}
        for row in rows:
            if only is not None and row["thread_id"] not in only:
                continue
            identity = row["thread_id"]
            native = indexed.get(identity) or (identity if row["client"] == "codex"
                                               else natives.get((row["client"], identity), identity))
            known[identity] = {"client": row["client"], "native_id": native, "cwd": row["cwd"],
                               "archived": row["attention"] == "archived",
                               "active_at": max(row["last_seen_at"] or 0, row["updated_at"] or 0),
                               "subagent": identity in indexed}
        return known

    def _discover(self, known: dict[str, dict], *, complete: bool) -> list[tuple[str, object]]:
        """(parent thread, subagent) for every subagent found beneath the given threads."""
        now = self.clock()
        recent = lambda thread: complete or not thread["archived"] and now - thread["active_at"] <= RECENT_SECONDS
        found: list[tuple[str, object]] = []
        codex = {thread["native_id"]: identity for identity, thread in known.items() if thread["client"] == "codex"}
        if codex:
            spawned = {}
            try:
                if complete:
                    # A subagent can spawn its own: follow each new generation.
                    requested, generation = set(), set(codex)
                    for _ in range(8):
                        if not generation:
                            break
                        requested |= generation
                        children = readers.codex_subagents(sorted(generation), now=now)
                        spawned.update({item.native_id: item for item in children})
                        generation = {item.native_id for item in children} - requested
                else:
                    spawned = {item.native_id: item for item in readers.codex_subagents(None, now=now)}
            except Exception:
                _LOGGER.warning("Could not read Codex subagents.", exc_info=True)

            def rooted(native, seen=()):
                """Whether the chain of spawning threads reaches a thread Ribbon Field knows."""
                if native in codex:
                    return True
                parent = spawned.get(native)
                return parent is not None and native not in seen and rooted(parent.parent_native_id, (*seen, native))
            for item in spawned.values():
                if not rooted(item.parent_native_id):
                    continue
                # A Codex thread is its own identifier, so the parent thread is the parent's.
                registered = item.native_id in codex
                if not complete and not registered and not item.running \
                        and (item.updated_at or item.created_at or 0) < now - RECENT_SECONDS:
                    continue
                found.append((codex.get(item.parent_native_id, item.parent_native_id), item))
        for identity, thread in known.items():
            if thread["client"] != "claude" or thread["subagent"] or not recent(thread):
                continue
            try:
                found.extend((identity, item) for item in readers.claude_subagents(thread["native_id"], now=now))
            except Exception:
                _LOGGER.warning("Could not read Claude subagents.", exc_info=True)
        antigravity = {thread["native_id"]: identity for identity, thread in known.items()
                       if thread["client"] == "antigravity" and (thread["subagent"] or recent(thread))}
        if antigravity:
            try:
                for item in readers.antigravity_subagents(list(antigravity), now=now):
                    if item.parent_native_id in antigravity:
                        found.append((antigravity[item.parent_native_id], item))
            except Exception:
                _LOGGER.warning("Could not read Antigravity subagents.", exc_info=True)
        return found

    # ---- Recording ----------------------------------------------------------------------

    def synchronize(self, parent_thread_ids=None) -> dict:
        """Bring the index up to date with the providers.

        With ``parent_thread_ids``, every subagent beneath those threads is
        recorded. Without, the recently active threads and recent subagents are.
        """
        with self.lock:
            return self._synchronize(parent_thread_ids)

    def _synchronize(self, parent_thread_ids) -> dict:
        with self.store.database_operation("native_subagents.synchronize", priority="background"):
            return self._synchronize_records(parent_thread_ids)

    def _synchronize_records(self, parent_thread_ids) -> dict:
        complete = parent_thread_ids is not None
        if complete:
            family = set(parent_thread_ids)
            with self.store.reading(), self.store._connection() as db:
                edges = parents(db)
            # The whole family: ancestors that are subagents and every indexed descendant.
            grown = True
            while grown:
                grown = False
                for child, parent in edges.items():
                    if (parent in family) != (child in family) and (parent in family or child in family):
                        family.update((child, parent))
                        grown = True
            known = self._known(family)
        else:
            known = self._known()
        if not known:
            return {"recorded": 0, "changed": 0}
        found = self._discover(known, complete=complete)
        identities = {}
        for parent, item in found:
            parent_native = item.parent_native_id
            identities[thread_identity(item.provider, parent_native, item.native_id)] = (parent, item)
        self.changed_parents = set()
        changed = self._record(identities) + self._cascade()
        if changed:
            self.changed(sorted(self.changed_parents))
        return {"recorded": len(identities), "changed": changed}

    def _record(self, identities: dict[str, tuple[str, object]]) -> int:
        if not identities:
            return 0
        now = self.clock()
        with self.store.reading(), self.store._connection() as db:
            previous = {row["thread_id"]: dict(row) for row in db.execute("SELECT * FROM native_subagents")}
            sessions = {row[0] for row in db.execute("SELECT session_id FROM sessions")}
            threads = {row["thread_id"]: dict(row) for row in db.execute(
                "SELECT thread_id, attention, workspace_project_id, original_request = '' AS unrequested FROM work_threads")}
            cwds = {row[0]: row[1] for row in db.execute("SELECT session_id, cwd FROM sessions")}
        changed = 0
        # Parents before their children, so a nested subagent finds its parent's rows.
        for thread_id, (parent, item) in sorted(identities.items(),
                                                key=lambda entry: (entry[1][1].created_at or 0, entry[0])):
            if parent not in threads and parent not in identities:
                continue
            state = "working" if item.running and not item.exited else "finished"
            before = previous.get(thread_id)
            created = thread_id not in sessions
            if created:
                cwd = item.cwd if item.cwd and Path(item.cwd).is_absolute() else cwds.get(parent) or "/"
                started = item.created_at or now
                seen = item.updated_at or started
                # The record is ended from the start: it holds the thread, and is never a
                # coordination session that others must declare their work against. A
                # Codex subagent that registers itself becomes a live session then.
                with self.store._connection() as db:
                    db.execute("""INSERT OR IGNORE INTO sessions (session_id, client, cwd, name, activity, bead_id,
                                      write_scope_json, started_at, last_seen_at, ended_at)
                                  VALUES (?, ?, ?, ?, 'idle', NULL, '[]', ?, ?, ?)""",
                               (thread_id, item.provider, cwd, _title(item), started, seen, seen))
                sessions.add(thread_id)
                cwds[thread_id] = cwd
            # Codex stores a subagent's instruction encrypted; the first message
            # it records for a subagent is its parent's, so no task is taken from it.
            task = "" if item.provider == "codex" else (item.task or "")[:TASK_CHARACTERS]
            values = {"parent_thread_id": parent, "provider": item.provider, "native_id": item.native_id,
                      "name": item.name or "", "role": item.role, "task": task,
                      "transcript_path": item.transcript_path, "state": state, "exited": int(bool(item.exited)),
                      "created_at": item.created_at, "updated_at": item.updated_at}
            if before is None or any(before[key] != value for key, value in values.items()):
                # Activity alone is recorded without announcing a change of the inventory.
                if before is None or any(before[key] != values[key] for key in DISPLAYED):
                    changed += 1
                    self.changed_parents.add(parent)
                # The parent is recorded before the thread exists, so the thread
                # never stands at the top level.
                with self.store._connection() as db:
                    db.execute("""INSERT INTO native_subagents (thread_id, parent_thread_id, provider, native_id, name, role,
                                      task, transcript_path, state, exited, created_at, updated_at, observed_at)
                                  VALUES (:thread_id, :parent_thread_id, :provider, :native_id, :name, :role, :task,
                                          :transcript_path, :state, :exited, :created_at, :updated_at, :observed_at)
                                  ON CONFLICT(thread_id) DO UPDATE SET
                                      parent_thread_id = excluded.parent_thread_id, provider = excluded.provider,
                                      native_id = excluded.native_id, name = excluded.name, role = excluded.role,
                                      task = excluded.task, transcript_path = excluded.transcript_path,
                                      state = excluded.state, exited = excluded.exited,
                                      created_at = excluded.created_at, updated_at = excluded.updated_at,
                                      observed_at = excluded.observed_at""",
                               {**values, "thread_id": thread_id, "observed_at": now})
            if thread_id not in threads:
                self.store.threads.ensure(thread_id, creation_title=_title(item) if created else None)
                project = (threads.get(parent) or {}).get("workspace_project_id")
                with self.store._connection() as db:
                    if created:
                        db.execute("UPDATE work_threads SET created_at = ?, updated_at = ? WHERE thread_id = ?",
                                   (item.created_at or now, item.updated_at or item.created_at or now, thread_id))
                    row = db.execute("SELECT attention, workspace_project_id FROM work_threads WHERE thread_id = ?",
                                     (thread_id,)).fetchone()
                    if project and row["workspace_project_id"] != project:
                        # A subagent belongs to its parent's Project.
                        self.store.threads.workspace_projects.assign(db, thread_id, project)
                threads[thread_id] = {"thread_id": thread_id, "attention": row["attention"], "unrequested": 1,
                                      "workspace_project_id": project or row["workspace_project_id"]}
            if before is None and threads[thread_id]["unrequested"] and task.strip():
                # The task the parent gave is the subagent's request.
                self.store.threads.capture_request(thread_id, task)
                threads[thread_id]["unrequested"] = 0
            # Placement follows the subagent's own transitions, so the user's
            # later choice for a thread stands until the subagent changes again.
            if before is None or before["state"] != state:
                attention = threads[thread_id]["attention"]
                if state == "finished" and attention != "archived":
                    self.store.threads.update(thread_id, attention="archived")
                    threads[thread_id]["attention"] = "archived"
                elif state == "working" and attention == "archived" and before is not None:
                    self.store.threads.update(thread_id, attention="now")
                    threads[thread_id]["attention"] = "now"
            if item.exited and (before is None or not before["exited"]):
                self._end(thread_id)
        return changed

    def _end(self, thread_id: str) -> None:
        """The subagent no longer exists at its provider: release what its session held."""
        try:
            if self.store.get_session(thread_id)["ended_at"] is not None:
                return  # Never a live session, or ended already.
            self.store.end_work(thread_id)
            self.store.end_session(thread_id)
        except CoordinationError:
            pass  # The session was removed meanwhile.

    def _cascade(self) -> int:
        """Close every subagent whose parent is closed."""
        with self.store.reading(), self.store._connection() as db:
            open_children = [(row[0], row[1]) for row in db.execute(
                """SELECT n.thread_id, n.parent_thread_id FROM native_subagents n
                   JOIN work_threads child ON child.thread_id = n.thread_id
                   JOIN work_threads parent ON parent.thread_id = n.parent_thread_id
                   WHERE parent.attention = 'archived' AND child.attention != 'archived'""")]
        for thread_id, parent in open_children:
            self.store.threads.update(thread_id, attention="archived")
            self._end(thread_id)
            self.changed_parents.add(parent)
        # A closed child can itself have had children.
        return len(open_children) + (self._cascade() if open_children else 0)

    def close_children(self, parent_thread_id: str) -> int:
        """Called when a thread closes: its subagents close with it."""
        with self.lock:
            self.changed_parents = set()
            closed = self._cascade()
            parents = sorted(self.changed_parents)
        if closed:
            self.changed(parents)
        return closed

    def synchronize_family(self, thread_id: str, *, immediate=False) -> None:
        """Record everything beneath one thread's family; repeated requests share a read."""
        now = time.monotonic()
        with self.lock:
            if not immediate and now - self.family_reads.get(thread_id, -FAMILY_INTERVAL_SECONDS) < FAMILY_INTERVAL_SECONDS:
                return
            if len(self.family_reads) > 512:
                self.family_reads.clear()
            self.family_reads[thread_id] = now
            try:
                self._synchronize([thread_id])
            except Exception:
                _LOGGER.warning("Could not synchronize a subagent family.", exc_info=True)

    def reconcile_registration(self, session_id: str) -> bool:
        """Place a Codex session that registered itself under the thread that spawned it.

        A Codex subagent inherits the coordination environment and registers
        under its own thread identifier. Without its parent it would stand as
        an empty top-level thread.
        """
        with self.store.reading(), self.store._connection() as db:
            if db.execute("SELECT 1 FROM native_subagents WHERE thread_id = ?", (session_id,)).fetchone():
                return True
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'browser_sessions'").fetchone() and db.execute(
                    "SELECT 1 FROM browser_sessions WHERE thread_id = ?", (session_id,)).fetchone():
                return False
        item = readers.codex_subagent(session_id, now=self.clock())
        if item is None:
            return False
        with self.store.reading(), self.store._connection() as db:
            parent = db.execute("SELECT 1 FROM work_threads WHERE thread_id = ?", (item.parent_native_id,)).fetchone()
        if parent is None:
            return False
        with self.lock:
            self._record({session_id: (item.parent_native_id, item)})
        self.changed([item.parent_native_id])
        return True

    # ---- Reading a transcript -----------------------------------------------------------

    def record(self, thread_id: str) -> dict | None:
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT * FROM native_subagents WHERE thread_id = ?", (thread_id,)).fetchone()
        return dict(row) if row else None

    def read_history(self, thread_id: str) -> dict:
        """The subagent's conversation, from the provider's own transcript."""
        record = self.record(thread_id)
        if record is None:
            raise CoordinationError("This thread is not a provider subagent.")
        path = record["transcript_path"]
        if record["provider"] == "codex" and (not path or not Path(path).exists()):
            # Codex moves a transcript when it archives the session.
            current = readers.codex_subagent(record["native_id"], now=self.clock())
            path = current.transcript_path if current else None
            if path and path != record["transcript_path"]:
                with self.store._connection() as db:
                    db.execute("UPDATE native_subagents SET transcript_path = ? WHERE thread_id = ?", (path, thread_id))
        if not path:
            raise CoordinationError("The provider no longer holds this subagent's transcript.")
        return readers.read_transcript(record["provider"], path, thread_id=thread_id)
