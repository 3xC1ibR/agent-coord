"""Creator, supervision and family-parent relations, rebuilt only when their tables change.

Every conversation open and every thread card needs the orchestration
creators of app agents, the explicit supervision relations and the parent of
each family member. Computing them reads whole tables: every creation
request, every supervisor transfer, every provider subagent, every delegation.
This module keeps one shared snapshot and validates it with a single
aggregate statement over those tables, so a warm open reads no family table
in full. The stamp covers each table's row count and latest write time, the
qualifying creation requests, and the titles and workspaces that describe the
creators, so a change in any of them rebuilds the snapshot.
"""
from __future__ import annotations

import threading
from collections import defaultdict

from .organization import app_agent_creators, describe_creators

FAMILY_TABLES = ("agent_supervisors", "native_subagents", "delegations", "app_control_requests", "workspace_roles")

_CREATION_INDEX = "app_control_creator_metadata"
_CREATION_FILTER = "operation = 'create' AND thread_id IS NOT NULL AND status IN ('running', 'completed', 'uncertain')"


def present_tables(db, names=FAMILY_TABLES + (_CREATION_INDEX,)) -> set[str]:
    """Tables and indexes that exist among ``names``: optional schema is created lazily."""
    placeholders = ", ".join("?" for _ in names)
    return {row[0] for row in db.execute(
        f"SELECT name FROM sqlite_master WHERE type IN ('table', 'index') AND name IN ({placeholders})", names)}


def family_stamp(db, present: set[str] | None = None) -> tuple:
    """One aggregate statement whose value changes with any family relation."""
    if present is None:
        present = present_tables(db)
    parts = ["(SELECT COUNT(*) FROM work_threads WHERE forked_from_thread_id IS NOT NULL)",
             "(SELECT COALESCE(MAX(created_at), 0) FROM work_threads WHERE forked_from_thread_id IS NOT NULL)"]
    if "agent_supervisors" in present:
        parts += ["(SELECT COUNT(*) FROM agent_supervisors)",
                  "(SELECT COALESCE(MAX(updated_at), 0) FROM agent_supervisors)"]
    if "native_subagents" in present:
        parts += ["(SELECT COUNT(*) FROM native_subagents)",
                  "(SELECT COALESCE(MAX(updated_at), 0) FROM native_subagents)",
                  "(SELECT COALESCE(MAX(observed_at), 0) FROM native_subagents)",
                  "(SELECT COALESCE(SUM(exited), 0) FROM native_subagents)"]
    if "delegations" in present:
        parts += ["(SELECT COUNT(*) FROM delegations)",
                  "(SELECT COALESCE(MAX(created_at), 0) FROM delegations)",
                  "(SELECT COALESCE(MAX(updated_at), 0) FROM delegations)"]
    if "workspace_roles" in present:
        parts += ["(SELECT COUNT(*) FROM workspace_roles)",
                  "(SELECT COALESCE(MAX(updated_at), 0) FROM workspace_roles)"]
    if "app_control_requests" in present:
        indexed = f" INDEXED BY {_CREATION_INDEX}" if _CREATION_INDEX in present else ""
        parts += [f"(SELECT COUNT(*) FROM app_control_requests{indexed} WHERE {_CREATION_FILTER})",
                  f"(SELECT COALESCE(MAX(created_at), 0) FROM app_control_requests{indexed} WHERE {_CREATION_FILTER})",
                  # Creator titles and workspaces come from the creators' own
                  # session and thread rows, read by key for each distinct creator.
                  f"""(SELECT COALESCE(GROUP_CONCAT(COALESCE(t.title, s.name, c.id) || '|' || COALESCE(t.project_cwd, s.cwd, '')
                              || '|' || COALESCE(s.cwd, ''), CHAR(10)), '')
                       FROM (SELECT DISTINCT sender_session_id AS id FROM app_control_requests{indexed}
                             WHERE {_CREATION_FILTER} ORDER BY sender_session_id) c
                       LEFT JOIN sessions s ON s.session_id = c.id
                       LEFT JOIN work_threads t ON t.thread_id = c.id)"""]
    return tuple(db.execute("SELECT " + ", ".join(parts)).fetchone())


def _break_cycles(parents: dict[str, str]) -> dict[str, str]:
    cleaned = dict(parents)
    for child in sorted(cleaned):
        seen, parent = {child}, cleaned.get(child)
        while parent and parent not in seen:
            seen.add(parent)
            parent = cleaned.get(parent)
        if parent:
            cleaned.pop(child, None)
    return cleaned


class FamilySnapshot:
    """Immutable family relations as of one stamp."""

    __slots__ = ("stamp", "creators", "relations", "parents", "acyclic_parents", "children")

    def __init__(self, stamp, creators, relations, parents):
        self.stamp = stamp
        self.creators = creators
        self.relations = relations
        self.parents = parents
        self.acyclic_parents = _break_cycles(parents)
        children = defaultdict(list)
        for child, parent in self.acyclic_parents.items():
            children[parent].append(child)
        self.children = dict(children)

    def component(self, thread_id: str) -> list[str]:
        """Every thread of the family that contains ``thread_id``, root first."""
        root = thread_id
        while self.acyclic_parents.get(root):
            root = self.acyclic_parents[root]
        members, seen, stack = [], set(), [root]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            members.append(current)
            stack.extend(self.children.get(current, ()))
        return members


class FamilySnapshotCache:
    """Shared, stamp-validated family relations for one BrowserSessions runtime."""

    def __init__(self, store, allows_workspace):
        self.store = store
        self.allows_workspace = allows_workspace
        self._lock = threading.Lock()
        self._snapshot: FamilySnapshot | None = None
        # The writer sequence that admitted no further scope since the stamp
        # was last compared; every write to the database passes through it.
        self._settled_sequence: int | None = None
        self.rebuilds = 0
        self.stamp_reads = 0

    def _quiescent_sequence(self) -> int | None:
        """The writer sequence when no write scope is open, else ``None``."""
        writer = self.store._writer
        with writer.condition:
            return writer.scope_sequence if writer.active_scope_id is None else None

    def read(self, db=None) -> FamilySnapshot:
        sequence = self._quiescent_sequence()
        with self._lock:
            cached = self._snapshot
            if cached is not None and sequence is not None and sequence == self._settled_sequence:
                return cached
        if db is None:
            with self.store.reading(), self.store._connection() as connection:
                return self.read(connection)
        present = present_tables(db)
        stamp = family_stamp(db, present)
        with self._lock:
            self.stamp_reads += 1
            cached = self._snapshot
            if cached is not None and cached.stamp == stamp:
                self._settled_sequence = sequence
                return cached
        from .agent_tree import family_parents
        from .supervision import overrides, relations
        creators = app_agent_creators(db)
        describe_creators(creators, self.allows_workspace)
        related = relations(db)
        parents = family_parents(db, creators, overrides(db, exists="agent_supervisors" in present))
        snapshot = FamilySnapshot(stamp, creators, related, parents)
        with self._lock:
            self._snapshot = snapshot
            self._settled_sequence = sequence
            self.rebuilds += 1
        return snapshot

    def invalidate(self) -> None:
        with self._lock:
            self._snapshot = None
            self._settled_sequence = None
