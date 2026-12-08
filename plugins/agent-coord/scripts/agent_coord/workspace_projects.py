"""Exclusive presentation membership, independent of execution and legacy Groups."""
from __future__ import annotations

import os
import uuid
from pathlib import Path

from .store import CoordinationError


def normalized_path(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4000 or "\0" in value:
        raise CoordinationError("Choose an absolute project directory.")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise CoordinationError("Choose an absolute project directory.")
    # Membership is lexical. A missing directory must not erase saved membership,
    # and resolving symlinks or inspecting repositories does not belong in a write.
    return os.path.normpath(str(path))


class WorkspaceProjectStore:
    def __init__(self, store):
        self.store = store

    @staticmethod
    def initialize(db):
        db.execute("""CREATE TABLE IF NOT EXISTS workspace_projects (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, default_cwd TEXT,
            position INTEGER NOT NULL DEFAULT 0, archived_at REAL,
            created_at REAL NOT NULL, updated_at REAL NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS workspace_project_roots (
            project_id TEXT NOT NULL REFERENCES workspace_projects(id) ON DELETE CASCADE,
            position INTEGER NOT NULL, path TEXT NOT NULL,
            PRIMARY KEY(project_id, position))""")
        columns = {row["name"] for row in db.execute("PRAGMA table_info(work_threads)")}
        if "workspace_project_id" not in columns:
            db.execute("ALTER TABLE work_threads ADD COLUMN workspace_project_id TEXT REFERENCES workspace_projects(id) ON DELETE SET NULL")
        if "workspace_project_source" not in columns:
            db.execute("ALTER TABLE work_threads ADD COLUMN workspace_project_source TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS threads_workspace_project ON work_threads(workspace_project_id, attention)")

    @staticmethod
    def resolve(db, reference):
        if not isinstance(reference, str) or not reference.strip():
            raise CoordinationError("Choose an existing project.")
        rows = db.execute("""SELECT DISTINCT p.* FROM workspace_projects p
            LEFT JOIN workspace_project_roots r ON r.project_id=p.id
            WHERE p.archived_at IS NULL AND (p.id=? OR p.name=? COLLATE NOCASE OR p.default_cwd=? OR r.path=?)""",
            (reference,) * 4).fetchall()
        exact = next((row for row in rows if row["id"] == reference), None)
        if exact is not None:
            return dict(exact)
        if len(rows) != 1:
            raise CoordinationError("Choose a unique project ID, name, or root directory.")
        return dict(rows[0])

    def get(self, reference):
        with self.store.reading(), self.store._connection() as db:
            return self.resolve(db, reference)

    def list(self):
        with self.store.reading(), self.store._connection() as db:
            roots = {}
            for row in db.execute("SELECT * FROM workspace_project_roots ORDER BY position"):
                roots.setdefault(row["project_id"], []).append(row["path"])
            return [{**dict(row), "cwd": row["default_cwd"], "roots": roots.get(row["id"], [])}
                    for row in db.execute("SELECT * FROM workspace_projects WHERE archived_at IS NULL ORDER BY position, id")]

    @staticmethod
    def _name(name):
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 160:
            raise CoordinationError("Project names must contain 1–160 characters.")
        return name.strip()

    def create(self, name, default_cwd, *, roots=None):
        name = self._name(name)
        directory = normalized_path(default_cwd) if default_cwd is not None else None
        paths = list(dict.fromkeys(normalized_path(path) for path in
                                  (roots if roots is not None else [directory] if directory else [])))
        if len(paths) > 128:
            raise CoordinationError("A project can have at most 128 root directories.")
        now = self.store.clock()
        with self.store.database_operation("workspace-project.create"), self.store._connection() as db:
            # Opening the same saved tab is idempotent, including concurrent windows.
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT id FROM workspace_projects WHERE default_cwd=? AND archived_at IS NULL ORDER BY position LIMIT 1", (directory,)).fetchone() if directory else None
            if existing:
                identity = existing["id"]
            else:
                identity = str(uuid.uuid4())
                position = db.execute("SELECT COALESCE(MAX(position), -1)+1 FROM workspace_projects").fetchone()[0]
                db.execute("INSERT INTO workspace_projects VALUES (?,?,?,?,NULL,?,?)", (identity, name, directory, position, now, now))
                db.executemany("INSERT INTO workspace_project_roots VALUES (?,?,?)", [(identity, i, path) for i, path in enumerate(paths)])
                self.rebind(db)
        return self.get(identity)

    def open(self, path):
        directory = normalized_path(path)
        project = self.create(Path(directory).name or directory, directory)
        return {**project, "cwd": project["default_cwd"]}

    def rename(self, reference, name):
        name = self._name(name)
        with self.store.database_operation("workspace-project.rename"), self.store._connection() as db:
            project = self.resolve(db, reference)
            db.execute("UPDATE workspace_projects SET name=?, updated_at=? WHERE id=?", (name, self.store.clock(), project["id"]))
        return self.get(project["id"])

    @staticmethod
    def root_inventory(db):
        return [(row["project_id"], Path(row["path"])) for row in db.execute("""SELECT r.* FROM workspace_project_roots r
            JOIN workspace_projects p ON p.id=r.project_id WHERE p.archived_at IS NULL
            ORDER BY length(r.path) DESC, p.position, p.id, r.position""")]

    @staticmethod
    def most_specific(cwd, roots):
        directory = Path(cwd)
        return next((identity for identity, root in roots if directory.is_relative_to(root)), None)

    def rebind(self, db):
        """Only initial and automatically derived assignments may follow roots."""
        roots = self.root_inventory(db)
        changes = []
        for row in db.execute("""SELECT t.thread_id, t.workspace_project_id, s.cwd FROM work_threads t
            JOIN sessions s ON s.session_id=t.thread_id
            WHERE t.workspace_project_source IS NULL OR t.workspace_project_source='auto'"""):
            identity = self.most_specific(row["cwd"], roots)
            if identity != row["workspace_project_id"]:
                changes.append((identity, row["thread_id"]))
        db.executemany("UPDATE work_threads SET workspace_project_id=?, workspace_project_source='auto' WHERE thread_id=?", changes)

    def bind_new(self, db, thread_id, cwd):
        identity = self.most_specific(cwd, self.root_inventory(db))
        db.execute("""UPDATE work_threads SET workspace_project_id=?, workspace_project_source='auto'
            WHERE thread_id=? AND workspace_project_id IS NULL AND workspace_project_source IS NULL""", (identity, thread_id))

    @staticmethod
    def inherit(db, child, parent):
        db.execute("""UPDATE work_threads SET workspace_project_id=(SELECT workspace_project_id FROM work_threads WHERE thread_id=?),
            workspace_project_source='inherited' WHERE thread_id=? AND workspace_project_source IS NOT 'explicit'""", (parent, child))

    def assign(self, db, thread_id, reference):
        project = self.resolve(db, reference)
        db.execute("UPDATE work_threads SET workspace_project_id=?, workspace_project_source='explicit' WHERE thread_id=?", (project["id"], thread_id))
