"""Asks: durable items an agent addresses to the user, resolved in one place.

An ask is a persisted item tied to the asking session. It has a kind (decision,
action, approval, review or request) and the user closes it with a resolution
for that kind. The resolution travels back through the ordinary message path,
so an idle asker resumes exactly the way it does for a peer message. Blocking
asks also mark the thread as needing the user; non-blocking asks state a
default and let the agent continue.

An ask filed by the holder of a workspace role belongs to that role. Its asker
stays on record, but its owner is whoever holds the role when the ask is acted
on: that session may withdraw, supersede or wait on it, and it receives the
resolution. A role without a live holder has no owner. A resolution recorded
then is held, never sent to a retired holder, and reaches the next holder once.
An ordinary ask belongs to its asking thread.
"""
from __future__ import annotations

import json
import math
import statistics
import time
from datetime import datetime
from typing import Any, Callable
from urllib.parse import urlsplit

from .store import CoordinationError, _iso

MAX_QUESTION = 2000
MAX_CONTEXT = 4000
MAX_OPTION = 200
MAX_OPTIONS = 8
MAX_ANSWER = 4000
MAX_NOTE = 4000
MAX_UNBLOCKS = 1000
MAX_LINK = 2000
MAX_PROJECT = 160
MAX_REQUEST_ID = 200
MAX_EFFORT_MINUTES = 7 * 24 * 60
MAX_LISTED = 500
KINDS = ("decision", "action", "approval", "review", "request")
DEFAULT_KIND = "decision"
RESOLUTIONS = {
    "decision": ("answered",),
    "action": ("done", "not_done"),
    "approval": ("approved", "declined"),
    "review": ("accepted", "changes_requested"),
    "request": ("granted", "declined"),
}
DISMISSED = "dismissed"
ANSWERED = "answered"
STATUSES = ("open", "resolved", "withdrawn")
# Rows written before the kinds migration used this status for a resolved decision.
LEGACY_RESOLVED_STATUS = "answered"
KINDS_REQUIRING_UNBLOCKS = ("action", "request")
STALE_AFTER_SECONDS = 72 * 3600
MAX_REPLY_REQUEST_ID = 160
REPLY_TITLE_CHARACTERS = 120
DEFAULT_POLL_SECONDS = 2.0
THREAD_PREFIX = "ask:"

_ADDED_COLUMNS = (
    ("fields_json", "TEXT"),
    ("values_json", "TEXT"),
    ("kind", "TEXT NOT NULL DEFAULT 'decision'"),
    ("unblocks", "TEXT"),
    ("effort_minutes", "INTEGER"),
    ("link", "TEXT"),
    ("due_at", "REAL"),
    ("project", "TEXT"),
    ("request_id", "TEXT"),
    ("resolution", "TEXT"),
    ("note", "TEXT"),
    ("resolved_at", "REAL"),
    ("snoozed_until", "REAL"),
    # What the user last replied without resolving the ask, and when.
    ("reply_text", "TEXT"),
    ("replied_at", "REAL"),
    # The workspace role that owns an ask its holder filed; NULL for an ordinary ask.
    ("role_id", "TEXT"),
)


def initialize_schema(db) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS asks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL REFERENCES sessions(session_id),
        question TEXT NOT NULL,
        options_json TEXT NOT NULL DEFAULT '[]',
        blocking INTEGER NOT NULL DEFAULT 0,
        context TEXT,
        status TEXT NOT NULL DEFAULT 'open',
        answer TEXT,
        answer_message_id INTEGER REFERENCES messages(id),
        supersedes INTEGER REFERENCES asks(id),
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        answered_at REAL,
        withdrawn_at REAL,
        notification_claimed_at REAL
    )""")
    existing = {row["name"] for row in db.execute("PRAGMA table_info(asks)")}
    for column, definition in _ADDED_COLUMNS:
        if column not in existing:
            db.execute(f"ALTER TABLE asks ADD COLUMN {column} {definition}")
    # Asks answered before kinds existed become resolved decisions.
    db.execute("""UPDATE asks SET status = 'resolved', resolution = COALESCE(resolution, 'answered'),
        resolved_at = COALESCE(resolved_at, answered_at, updated_at) WHERE status = 'answered'""")
    db.execute("CREATE INDEX IF NOT EXISTS asks_open_idx ON asks(status, blocking, created_at)")
    db.execute("CREATE INDEX IF NOT EXISTS asks_session_idx ON asks(session_id, status)")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS asks_request_idx ON asks(session_id, request_id)
        WHERE request_id IS NOT NULL""")
    db.execute("CREATE INDEX IF NOT EXISTS asks_role_idx ON asks(role_id, status) WHERE role_id IS NOT NULL")
    # The conversation each reply request reached first, so a retry after a transfer cannot reach a second one.
    db.execute("""CREATE TABLE IF NOT EXISTS ask_reply_requests (
        ask_id INTEGER NOT NULL REFERENCES asks(id), request_id TEXT NOT NULL, thread_id TEXT NOT NULL,
        created_at REAL NOT NULL, PRIMARY KEY (ask_id, request_id))""")
    attribute_open_asks(db)


def message_thread(ask_id: int, asker: str, recipient: str) -> str:
    """Message thread of an ask's notices to one recipient; each thread joins one participant pair.

    The asker keeps the original thread. A role's later holder gets its own.
    """
    return f"{THREAD_PREFIX}{ask_id}" if recipient == asker else f"{THREAD_PREFIX}{ask_id}:{recipient}"


class AskOwnerChangedError(CoordinationError):
    """The conversation a client named does not own the ask now; owner_session_id names the one that does."""

    def __init__(self, ask_id, owner_session_id):
        super().__init__(f"Ask {ask_id} now belongs to another conversation. Review it and send again."
                         if owner_session_id else f"Ask {ask_id} belongs to a role that has no holder.")
        self.owner_session_id = owner_session_id


def reply_reference(ask: dict[str, Any]) -> str:
    """How a reply names its ask to the agent: number, title and that it is still open."""
    title = ask["question"].strip().split("\n", 1)[0].strip()
    if len(title) > REPLY_TITLE_CHARACTERS:
        title = title[:REPLY_TITLE_CHARACTERS - 1].rstrip() + "\u2026"
    return f'Re ask #{ask["id"]} "{title}" (still open): '


def _role_tables(db) -> bool:
    return db.execute("""SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'
        AND name IN ('workspace_roles', 'workspace_role_appointments')""").fetchone()[0] == 2


def role_at(db, session_id: str, moment: float) -> str | None:
    """The role a session held at a moment according to appointment history, or None.

    Every change of holder is recorded with the change. A role counts only when
    its record is one continuous chain, from vacant through each holder to the
    current holder, and the moment lies strictly inside one of this session's
    tenures. The role's workspace must contain, or lie within, the session's
    directory. Any other case is ambiguous, and the ask stays with its thread.
    """
    if not _role_tables(db):
        return None
    from .workspace_roles import _visible
    found = []
    for role_id, in db.execute("""SELECT DISTINCT role_id FROM workspace_role_appointments
            WHERE to_session_id = ?""", (session_id,)).fetchall():
        role = db.execute("SELECT workspace, holder_session_id FROM workspace_roles WHERE role_id = ?",
                          (role_id,)).fetchone()
        if role is None:
            continue
        holder, started, continuous, tenures = None, None, True, []
        for link in db.execute("""SELECT from_session_id, to_session_id, created_at FROM workspace_role_appointments
                WHERE role_id = ? ORDER BY id""", (role_id,)):
            if link["from_session_id"] != holder or (started is not None and link["created_at"] < started):
                continuous = False
                break
            if holder == session_id:
                tenures.append((started, link["created_at"]))
            holder, started = link["to_session_id"], link["created_at"]
        if not continuous or holder != role["holder_session_id"]:
            continue
        if holder == session_id:
            tenures.append((started, math.inf))
        if any(begin < moment < end for begin, end in tenures):
            found.append((role_id, role["workspace"]))
    if len(found) != 1:
        return None
    session = db.execute("SELECT cwd FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    return found[0][0] if session and _visible(found[0][1], session["cwd"]) else None


def attribute_open_asks(db) -> int:
    """Schema upgrade: an open ask filed during its asker's tenure of a role belongs to that role.

    Repeated on each upgrade, so an ask filed while an older runtime served is attributed too.
    """
    if not _role_tables(db):
        return 0
    changed = 0
    for row in db.execute("SELECT id, session_id, created_at FROM asks WHERE status = 'open' AND role_id IS NULL").fetchall():
        role_id = role_at(db, row["session_id"], row["created_at"])
        if role_id is not None:
            changed += db.execute("UPDATE asks SET role_id = ? WHERE id = ? AND role_id IS NULL",
                                  (role_id, row["id"])).rowcount
    return changed


def filing_role(db, session_id: str) -> str | None:
    """The role a new ask from this session belongs to: the role it holds now, in its workspace."""
    if not _role_tables(db):
        return None
    from .workspace_roles import _visible
    row = db.execute("""SELECT r.role_id, r.workspace, s.cwd FROM workspace_roles r
        JOIN sessions s ON s.session_id = r.holder_session_id WHERE r.holder_session_id = ?""", (session_id,)).fetchone()
    return row["role_id"] if row and _visible(row["workspace"], row["cwd"]) else None


def role_holders(db, role_ids) -> dict[str, dict[str, Any]]:
    """Name and live holder of each role; a vacant role, or one whose holder retired, has holder None.

    A deleted role is absent, so its asks have no owner.
    """
    ids = sorted({role_id for role_id in role_ids if role_id})
    # Only a database with the role tables has asks that name a role.
    if not ids:
        return {}
    from .supervision import retired
    roles = {}
    for row in db.execute("SELECT role_id, name, holder_session_id FROM workspace_roles WHERE role_id IN ("
                          + ",".join("?" * len(ids)) + ")", ids).fetchall():
        holder = row["holder_session_id"]
        roles[row["role_id"]] = {"name": row["name"], "holder": holder if holder and not retired(db, holder) else None}
    return roles


def _role_id(row) -> str | None:
    # A reader may open a database whose update has not added the column yet.
    return row["role_id"] if "role_id" in row.keys() else None


def _owner(row, roles) -> str | None:
    """The session that may act on an ask and receives its resolution now."""
    role_id = _role_id(row)
    if role_id is None:
        return row["session_id"]
    return roles.get(role_id, {}).get("holder")


def _records(db, rows, owner: str | None = None) -> list[dict[str, Any]]:
    """Each ask with its owner now; with owner, only the asks that session owns."""
    roles = role_holders(db, [_role_id(row) for row in rows])
    return [_record(row, roles) for row in rows if owner is None or _owner(row, roles) == owner]


def _refusal(ask_id, row, roles) -> str:
    role_id = _role_id(row)
    if role_id is None:
        return f"Ask {ask_id} is not yours."
    role = roles.get(role_id)
    if role is None:
        return f"Ask {ask_id} belonged to a role that no longer exists."
    if role["holder"] is None:
        return f"Ask {ask_id} belongs to role {role['name']!r}, which has no holder."
    return f"Ask {ask_id} belongs to role {role['name']!r}; only its current holder can act on it."


def _authorize(db, ask_id, row, session_id) -> dict[str, dict[str, Any]]:
    """Fail unless the caller owns the ask at this moment; returns the role state read."""
    roles = role_holders(db, [_role_id(row)])
    if _owner(row, roles) != session_id:
        raise CoordinationError(_refusal(ask_id, row, roles))
    return roles


def _held_header(row, roles, recipient) -> str | None:
    """Explain a resolution that reaches a role's holder other than the asker."""
    if _role_id(row) is None or recipient == row["session_id"]:
        return None
    return (f"Ask #{row['id']} belongs to role {roles[_role_id(row)]['name']!r}, which you hold now. "
            "An earlier holder filed it.")


def _role_column(db) -> bool:
    return _role_tables(db) and db.execute(
        "SELECT 1 FROM pragma_table_info('asks') WHERE name = 'role_id'").fetchone() is not None


def held_resolutions(store, db, workspace=None) -> list[int]:
    """Resolved role asks still waiting for a live holder that now has one. Read-only."""
    if not store.asks.role_schema(db):
        return []
    rows = db.execute("""SELECT a.id, a.role_id, r.workspace FROM asks a JOIN workspace_roles r ON r.role_id = a.role_id
        WHERE a.role_id IS NOT NULL AND a.status = 'resolved' AND a.answer_message_id IS NULL ORDER BY a.id""").fetchall()
    if workspace is not None:
        from .workspace_roles import _visible
        rows = [row for row in rows if _visible(row["workspace"], workspace)]
    roles = role_holders(db, [row["role_id"] for row in rows])
    return [row["id"] for row in rows if roles.get(row["role_id"], {}).get("holder")]


def deliver_held(store, db, *, role_id=None, ask_ids=None) -> int:
    """Inside the caller's write transaction: send held resolutions to their role's live holder, once each."""
    if not store.asks.role_schema(db):
        return 0
    if role_id is not None:
        rows = db.execute("""SELECT * FROM asks WHERE role_id = ? AND status = 'resolved'
            AND answer_message_id IS NULL ORDER BY id""", (role_id,)).fetchall()
    else:
        ids = list(ask_ids or ())
        rows = db.execute("SELECT * FROM asks WHERE answer_message_id IS NULL AND status = 'resolved' "
                          "AND role_id IS NOT NULL AND id IN (" + ",".join("?" * len(ids)) + ") ORDER BY id",
                          ids).fetchall() if ids else []
    roles = role_holders(db, [row["role_id"] for row in rows])
    now, delivered = store.clock(), 0
    for row in rows:
        holder = _owner(row, roles)
        if holder is None:
            continue
        record = _record(row, roles)
        body = (f"Ask #{row['id']} belongs to role {record['role_name']!r}, which you hold now. "
                "The user resolved it while the role had no holder.\n\n"
                + resolution_message(record, row["values_json"]))
        message, _ = store._insert_message(
            db, sender_session_id=holder, recipient_session_id=holder, body=body,
            classification="action_required", thread_id=message_thread(row["id"], row["session_id"], holder),
            reply_required=False, now=now)
        delivered += db.execute("""UPDATE asks SET answer_message_id = ?, updated_at = ?
            WHERE id = ? AND answer_message_id IS NULL""", (message["id"], now, row["id"])).rowcount
    return delivered


def _text(value: Any, label: str, limit: int, *, required: bool) -> str | None:
    if value is None:
        if required:
            raise CoordinationError(f"{label} must not be empty.")
        return None
    if not isinstance(value, str):
        raise CoordinationError(f"{label} must be text.")
    text = value.strip()
    if not text:
        if required:
            raise CoordinationError(f"{label} must not be empty.")
        return None
    if len(text) > limit:
        raise CoordinationError(f"{label} must be at most {limit} characters.")
    return text


def _options(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise CoordinationError("Options must be a list of short answer choices.")
    options: list[str] = []
    for option in value:
        text = _text(option, "Each option", MAX_OPTION, required=True)
        if text in options:
            raise CoordinationError(f"Duplicate option: {text}.")
        options.append(text)
    if len(options) > MAX_OPTIONS:
        raise CoordinationError(f"Use at most {MAX_OPTIONS} options.")
    if len(options) == 1:
        raise CoordinationError("Offer at least two options, or none for a free-text answer.")
    return options


def _kind(value: Any) -> str:
    if value is None:
        return DEFAULT_KIND
    if value not in KINDS:
        raise CoordinationError("Ask kind must be one of: " + ", ".join(KINDS) + ".")
    return value


def _effort(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_EFFORT_MINUTES:
        raise CoordinationError(f"Effort must be a whole number of minutes from 1 to {MAX_EFFORT_MINUTES}.")
    return value


def _link(value: Any) -> str | None:
    """Where the user acts: an HTTPS URL, an agentcoord:// link or an absolute file path."""
    link = _text(value, "Link", MAX_LINK, required=False)
    if link is None:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in link):
        raise CoordinationError("Link must not contain control characters.")
    if link.startswith("/"):
        return link
    if any(character.isspace() for character in link):
        raise CoordinationError("Link must not contain spaces.")
    parts = urlsplit(link)
    if parts.scheme == "https" and parts.netloc:
        return link
    if parts.scheme == "agentcoord" and (parts.netloc or parts.path):
        return link
    raise CoordinationError("Link must be an HTTPS URL, an agentcoord:// link, or an absolute file path.")


def timestamp(value: Any, label: str) -> float | None:
    """Unix seconds or ISO 8601 text; a date alone means the end of that local day."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise CoordinationError(f"{label} must be Unix seconds or an ISO 8601 date or time.")
    if isinstance(value, (int, float)):
        moment = float(value)
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            moment = float(text)
        except ValueError:
            try:
                if len(text) == 10:
                    parsed = datetime.fromisoformat(text + "T23:59:59")
                else:
                    parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text[-1] in "Zz" else text)
            except ValueError as exc:
                raise CoordinationError(f"{label} must be Unix seconds or an ISO 8601 date or time.") from exc
            # A time without an offset is local time, as the user would read it.
            moment = parsed.timestamp() if parsed.tzinfo else time.mktime(parsed.timetuple())
    else:
        raise CoordinationError(f"{label} must be Unix seconds or an ISO 8601 date or time.")
    if not math.isfinite(moment) or moment < 0:
        raise CoordinationError(f"{label} must be a valid time.")
    return moment


def normalized_title(text: str) -> str:
    """Comparison key for duplicate prevention: case, spacing and final punctuation are ignored."""
    return " ".join(text.casefold().split()).rstrip(" .?!")


def allowed_resolutions(kind: str) -> tuple[str, ...]:
    return (*RESOLUTIONS[kind], DISMISSED)


def _status(row) -> str:
    return "resolved" if row["status"] == LEGACY_RESOLVED_STATUS else row["status"]


def _record(row, roles=None) -> dict[str, Any]:
    status = _status(row)
    role_id = _role_id(row)
    role = (roles or {}).get(role_id) if role_id else None
    resolution = row["resolution"] or (ANSWERED if row["status"] == LEGACY_RESOLVED_STATUS else None)
    resolved_at = row["resolved_at"] if row["resolved_at"] is not None else (
        row["answered_at"] if status == "resolved" else None)
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "kind": row["kind"],
        "question": row["question"],
        "options": json.loads(row["options_json"]),
        "fields": json.loads(row["fields_json"]) if "fields_json" in row.keys() and row["fields_json"] is not None else None,
        "values": json.loads(row["values_json"]) if "values_json" in row.keys() and row["values_json"] is not None else None,
        "blocking": bool(row["blocking"]),
        "context": row["context"],
        "unblocks": row["unblocks"],
        "effort_minutes": row["effort_minutes"],
        "link": row["link"],
        "due_at": _iso(row["due_at"]),
        "project": row["project"],
        "request_id": row["request_id"],
        "status": status,
        "resolution": resolution,
        "answer": row["answer"],
        "note": row["note"],
        "answer_message_id": row["answer_message_id"],
        "supersedes": row["supersedes"],
        "created_at": _iso(row["created_at"]),
        "updated_at": _iso(row["updated_at"]),
        "resolved_at": _iso(resolved_at),
        # Retained for readers written before kinds: set only for an answered decision.
        "answered_at": _iso(resolved_at if resolution == ANSWERED else None),
        "withdrawn_at": _iso(row["withdrawn_at"]),
        "snoozed_until": _iso(row["snoozed_until"]),
        # A reader may open a database whose update has not added these columns yet.
        "reply_text": row["reply_text"] if "reply_text" in row.keys() else None,
        "replied_at": _iso(row["replied_at"] if "replied_at" in row.keys() else None),
        "notification_claimed": row["notification_claimed_at"] is not None,
        # The asker stays session_id. A role's ask belongs to its live holder, and to nobody while the role has none.
        "role_id": role_id,
        "role_name": role["name"] if role else None,
        "owner_session_id": row["session_id"] if role_id is None else role["holder"] if role else None,
    }


def answer_body(ask: dict[str, Any], answer: str, note: str | None = None) -> str:
    mode = "blocking" if ask["blocking"] else "non-blocking"
    lines = [f"The user answered your {mode} ask #{ask['id']}.", "", f"Question: {ask['question']}"]
    if ask["context"]:
        lines.append(f"Your context: {ask['context']}")
    lines += ["", f"Answer: {answer}"]
    if note:
        lines.append(f"Note: {note}")
    return "\n".join(lines)


def resolution_body(ask: dict[str, Any], resolution: str, note: str | None = None) -> str:
    """Message delivered to the asking session when the user resolves a non-decision outcome."""
    mode = "blocking" if ask["blocking"] else "non-blocking"
    label = resolution.replace("_", " ")
    if resolution == DISMISSED:
        lines = [f"The user dismissed your {mode} {ask['kind']} ask #{ask['id']} without acting on it."]
    else:
        lines = [f"The user resolved your {mode} {ask['kind']} ask #{ask['id']}: {label}."]
    lines += ["", f"Ask: {ask['question']}"]
    if ask["context"]:
        lines.append(f"Your context: {ask['context']}")
    if ask["unblocks"]:
        lines.append(f"Unblocks: {ask['unblocks']}")
    lines += ["", f"Resolution: {label}"]
    if note:
        lines.append(f"Note: {note}")
    if resolution == "done":
        lines += ["", "Verify the result before relying on it."]
    elif resolution == DISMISSED:
        lines += ["", "Do not assume it happened. Continue on your stated default, and ask again only if it still matters."]
    return "\n".join(lines)


def resolution_message(ask: dict[str, Any], values_json: str | None) -> str:
    """The message a resolution sends, built from the resolution the ask records."""
    if ask["resolution"] == ANSWERED:
        body = answer_body(ask, ask["answer"], ask["note"])
    else:
        body = resolution_body(ask, ask["resolution"], ask["note"])
        if values_json is not None:
            body += "\nAnswer: " + ask["answer"]
    if values_json is not None:
        body += "\n\nValues: " + values_json
    return body


def _positive_id(value: Any, message: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise CoordinationError(message)
    return value


def _percentile(ordered: list[float], fraction: float) -> float:
    """Nearest-rank percentile; honest for the small samples asks produce."""
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


_DISPLAY_QUERY = """SELECT a.*, t.title AS thread_title, t.attention, p.name AS project_name,
        s.cwd, s.client, s.last_seen_at
    FROM asks a JOIN sessions s ON s.session_id = a.session_id
    LEFT JOIN work_threads t ON t.thread_id = a.session_id
    LEFT JOIN work_projects p ON p.id = t.project_id"""
# The thread of a role's holder that owns an ask another holder filed.
_OWNER_QUERY = """SELECT s.session_id, t.title AS thread_title, t.attention, s.cwd, s.client, s.last_seen_at
    FROM sessions s LEFT JOIN work_threads t ON t.thread_id = s.session_id"""


def _owned_clause(session_id: str, roles: bool) -> tuple[str, list[Any]]:
    """Asks a session may own now: its ordinary asks and every ask of a role it holds.

    One condition of the caller's query, so a session that holds no role reads
    nothing more. A holder that retired owns none of its role's asks; callers
    keep only the rows whose _owner is the session.
    """
    if not roles:
        return "a.session_id = ?", [session_id]
    return ("((a.role_id IS NULL AND a.session_id = ?) OR a.role_id IN "
            "(SELECT role_id FROM workspace_roles WHERE holder_session_id = ?))"), [session_id, session_id]


class AskStore:
    def __init__(self, store, *, initialize=True):
        self.store = store
        self._roles = False
        if not initialize:
            return
        with store._connection() as db:
            initialize_schema(db)

    def role_schema(self, db) -> bool:
        """Whether asks can belong to roles in this database.

        A schema only grows, so a confirmed answer is kept. Checking once spares
        each read its catalog statements, and the pooled connection its repair
        after a pragma.
        """
        if not self._roles:
            self._roles = _role_column(db)
        return self._roles

    # -- reads -----------------------------------------------------------
    def get(self, ask_id: Any) -> dict[str, Any]:
        _positive_id(ask_id, "Ask ID must be a positive integer.")
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
            if row is None:
                raise CoordinationError(f"Unknown ask: {ask_id}.")
            return _records(db, [row])[0]

    @staticmethod
    def _status_clause(status: str | None) -> tuple[str | None, list[Any]]:
        if status in (None, "all"):
            return None, []
        if status in ("resolved", LEGACY_RESOLVED_STATUS):
            return "a.status IN ('resolved', 'answered')", []
        if status not in STATUSES:
            raise CoordinationError("Ask status must be open, resolved, withdrawn, or all.")
        return "a.status = ?", [status]

    def list(self, *, status: str | None = "open", session_id: str | None = None,
             blocking: bool | None = None, since: float | None = None) -> list[dict[str, Any]]:
        """Asks by status; with session_id, the asks that session owns now."""
        clause, params = self._status_clause(status)
        clauses = [clause] if clause else []
        if blocking is not None:
            clauses.append("a.blocking = ?"); params.append(int(blocking))
        if since is not None:
            clauses.append("a.created_at >= ?"); params.append(since)
        with self.store.reading(), self.store._connection() as db:
            if session_id is not None:
                owned, values = _owned_clause(session_id, self.role_schema(db))
                clauses.append(owned); params += values
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = db.execute("SELECT a.* FROM asks a" + where + " ORDER BY a.blocking DESC, a.created_at, a.id",
                              params).fetchall()
            return _records(db, rows, session_id)

    @staticmethod
    def _displays(db, rows, now: float, owner: str | None = None) -> list[dict[str, Any]]:
        """Each ask with the fields and derived states the Queue shows, read from its owner's thread.

        With owner, only the asks that session owns.
        """
        roles = role_holders(db, [_role_id(row) for row in rows])
        if owner is not None:
            rows = [row for row in rows if _owner(row, roles) == owner]
        others = sorted({owner for row in rows if (owner := _owner(row, roles)) not in (None, row["session_id"])})
        threads = {row["session_id"]: row for row in db.execute(
            _OWNER_QUERY + " WHERE s.session_id IN (" + ",".join("?" * len(others)) + ")", others)} if others else {}
        return [AskStore._display(row, now, roles, threads) for row in rows]

    @staticmethod
    def _display(row, now: float, roles, threads) -> dict[str, Any]:
        item = _record(row, roles)
        owner = item["owner_session_id"]
        thread = row if owner == row["session_id"] else threads.get(owner)
        is_open = item["status"] == "open"
        if thread is None:
            # A role without a live holder: no conversation can act on the ask until the user appoints one.
            title, attention, cwd, client, thread_closed = item["role_name"] or row["thread_title"], None, row["cwd"], None, False
            last_seen, stale_reason = row["last_seen_at"], "role_vacant" if is_open else None
        else:
            title, attention, cwd, client = thread["thread_title"], thread["attention"], thread["cwd"], thread["client"]
            thread_closed, last_seen, stale_reason = attention == "archived", thread["last_seen_at"], None
            if is_open:
                inactive = now - last_seen >= STALE_AFTER_SECONDS
                stale_reason = "thread_closed" if thread_closed else "inactive" if inactive else None
        item.update(
            thread_title=title or owner or row["session_id"], attention=attention,
            project_name=row["project_name"], project_label=row["project"] or row["project_name"],
            cwd=cwd, client=client,
            age_seconds=max(0, int(now - row["created_at"])),
            idle_seconds=max(0, int(now - last_seen)),
            thread_closed=thread_closed, stale=stale_reason is not None, stale_reason=stale_reason,
            overdue=bool(is_open and row["due_at"] is not None and row["due_at"] < now),
            snoozed=bool(is_open and row["snoozed_until"] is not None and row["snoozed_until"] > now),
            resolutions=list(allowed_resolutions(row["kind"])))
        return item

    def overview(self, *, status: str | None = "open", since: float | None = None,
                 session_id: str | None = None) -> list[dict[str, Any]]:
        """Asks across every thread with display fields and stale, overdue and snoozed states.

        With session_id, only the asks that session owns now. Open asks list
        blocking first, oldest first. Other selections list the most recently
        changed first, capped at MAX_LISTED.
        """
        clause, params = self._status_clause(status)
        clauses = [clause] if clause else []
        if since is not None:
            clauses.append("a.created_at >= ?"); params.append(since)
        order = (" ORDER BY a.blocking DESC, a.created_at, a.id" if status == "open"
                 else f" ORDER BY a.updated_at DESC, a.id DESC LIMIT {MAX_LISTED}")
        now = self.store.clock()
        with self.store.reading(), self.store._connection() as db:
            if session_id is not None:
                owned, values = _owned_clause(session_id, self.role_schema(db))
                clauses.append(owned); params += values
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = db.execute(_DISPLAY_QUERY + where + order, params).fetchall()
            return self._displays(db, rows, now, session_id)

    def show(self, ask_id: Any) -> dict[str, Any]:
        _positive_id(ask_id, "Ask ID must be a positive integer.")
        now = self.store.clock()
        with self.store.reading(), self.store._connection() as db:
            row = db.execute(_DISPLAY_QUERY + " WHERE a.id = ?", (ask_id,)).fetchone()
            if row is None:
                raise CoordinationError(f"Unknown ask: {ask_id}.")
            return self._displays(db, [row], now)[0]

    def metrics(self, *, since: float | None = None) -> dict[str, Any]:
        """Measure how asks are used: resolution latency, closure, rewrites, requests and blocked time.

        The period selects asks created at or after ``since``. Stale asks are
        the current state of every open ask, whatever the period.
        """
        now = self.store.clock()
        with self.store.reading(), self.store._connection() as db:
            rows = db.execute("""SELECT a.id, a.kind, a.status, a.resolution, a.blocking, a.supersedes,
                    a.created_at, a.resolved_at, a.answered_at, a.withdrawn_at, a.updated_at
                FROM asks a WHERE (? IS NULL OR a.created_at >= ?) ORDER BY a.id""", (since, since)).fetchall()
            open_rows = db.execute(_DISPLAY_QUERY + " WHERE a.status = 'open' ORDER BY a.id").fetchall()
            stale = [item for item in self._displays(db, open_rows, now) if item["stale"]]
        selected = {row["id"] for row in rows}
        superseded = {row["supersedes"] for row in rows if row["supersedes"] is not None}
        counts = {status: 0 for status in STATUSES}
        by_kind = {kind: 0 for kind in KINDS}
        resolutions: dict[str, int] = {}
        durations: dict[str, list[float]] = {kind: [] for kind in KINDS}
        requests = {"filed": 0, "open": 0, "granted": 0, "declined": 0, "dismissed": 0, "withdrawn": 0}
        blocked_seconds = 0.0
        withdrawn_superseded = 0
        chain_length: dict[int, int] = {}
        root_of: dict[int, int] = {}
        for row in rows:
            status = _status(row)
            counts[status] += 1
            by_kind[row["kind"]] += 1
            resolved_at = row["resolved_at"] if row["resolved_at"] is not None else row["answered_at"]
            closed_at = resolved_at if status == "resolved" else row["withdrawn_at"] if status == "withdrawn" else None
            if status == "resolved":
                resolution = row["resolution"] or ANSWERED
                resolutions[resolution] = resolutions.get(resolution, 0) + 1
                if resolved_at is not None:
                    durations[row["kind"]].append(max(0.0, resolved_at - row["created_at"]))
            elif status == "withdrawn" and row["id"] in superseded:
                withdrawn_superseded += 1
            if row["blocking"]:
                blocked_seconds += max(0.0, (closed_at if closed_at is not None else now) - row["created_at"])
            if row["kind"] == "request":
                requests["filed"] += 1
                if status == "resolved":
                    outcome = row["resolution"]
                    requests[outcome if outcome in requests else "dismissed"] += 1
                else:
                    requests[status] += 1
            # A rewrite always supersedes an earlier ask, so ascending IDs visit a chain root first.
            root = root_of.get(row["supersedes"], row["id"]) if row["supersedes"] in selected else row["id"]
            root_of[row["id"]] = root
            chain_length[root] = chain_length.get(root, 0) + 1

        def latency(values: list[float]) -> dict[str, Any]:
            ordered = sorted(values)
            if not ordered:
                return {"count": 0, "median_seconds": None, "p90_seconds": None}
            return {"count": len(ordered), "median_seconds": round(statistics.median(ordered), 1),
                    "p90_seconds": round(_percentile(ordered, 0.9), 1)}

        closed = counts["resolved"] + counts["withdrawn"]
        share = lambda part, whole: round(part / whole, 3) if whole else None
        needs = len(chain_length)
        return {
            "period": {"since": _iso(since), "as_of": _iso(now)},
            "asks": {"total": len(rows), **counts, "by_kind": by_kind},
            "time_to_resolution": {
                "all": latency([value for values in durations.values() for value in values]),
                **{kind: latency(values) for kind, values in durations.items()}},
            "closure": {
                "closed": closed, "resolved_by_user": counts["resolved"], "withdrawn_by_agent": counts["withdrawn"],
                "withdrawn_superseded": withdrawn_superseded,
                "withdrawn_without_successor": counts["withdrawn"] - withdrawn_superseded,
                "resolved_share": share(counts["resolved"], closed), "withdrawn_share": share(counts["withdrawn"], closed),
                "resolutions": dict(sorted(resolutions.items()))},
            "supersede_chains": {
                "distinct_needs": needs, "asks_per_need": round(len(rows) / needs, 2) if needs else None,
                "rewritten_needs": sum(1 for length in chain_length.values() if length > 1),
                "longest_chain": max(chain_length.values(), default=0)},
            "requests": {**requests, "granted_share": share(requests["granted"], requests["filed"])},
            "blocked_hours": round(blocked_seconds / 3600, 1),
            "stale": {"count": len(stale), "ask_ids": [item["id"] for item in stale]},
        }

    @staticmethod
    def open_blocking(db, thread_ids=None) -> dict[str, dict[str, Any]]:
        """Oldest open blocking ask per owning thread, for attention computation.

        A role's ask marks its live holder's thread; while the role has no holder it marks none.
        """
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'asks'").fetchone():
            return {}
        ids = None if thread_ids is None else set(thread_ids)
        if ids is not None and not ids:
            return {}
        rows = db.execute("SELECT * FROM asks WHERE status = 'open' AND blocking = 1 ORDER BY created_at, id").fetchall()
        roles = role_holders(db, [_role_id(row) for row in rows])
        result: dict[str, dict[str, Any]] = {}
        for row in rows:
            owner = _owner(row, roles)
            if owner is not None and (ids is None or owner in ids):
                result.setdefault(owner, {"id": row["id"], "question": row["question"],
                                          "created_at": row["created_at"], "blocking": True})
        return result

    # -- writes ----------------------------------------------------------
    def create(self, session_id: str, question: Any, *, options: Any = None, blocking: Any,
               context: Any = None, supersedes: Any = None, kind: Any = None, unblocks: Any = None,
               effort_minutes: Any = None, link: Any = None, due_at: Any = None, project: Any = None,
               request_id: Any = None, fields: Any = None) -> dict[str, Any]:
        """File an ask. A repeated request_id, or the title of an open ask, returns that ask.

        A role's holder files for the role: an open ask of the role with the same
        request_id or title returns that ask, whichever holder filed it.
        """
        if not isinstance(session_id, str) or not session_id.strip():
            raise CoordinationError("No caller session. Pass session_id from your hook context.")
        if not isinstance(blocking, bool):
            raise CoordinationError("Choose blocking or non-blocking explicitly.")
        kind = _kind(kind)
        text = _text(question, "Question", MAX_QUESTION, required=True)
        from .ask_fields import normalize_fields
        fields = normalize_fields(fields)
        fields_json = json.dumps(fields, allow_nan=False) if fields is not None else None
        choices = _options(options)
        if choices and kind != "decision":
            raise CoordinationError(f"Options apply to decisions; a {kind} is resolved with "
                                    + " or ".join(RESOLUTIONS[kind]) + ".")
        why = _text(context, "Context", MAX_CONTEXT, required=False)
        if not blocking and not why:
            raise CoordinationError("A non-blocking ask must state the default you will proceed with in context.")
        gain = _text(unblocks, "Unblocks", MAX_UNBLOCKS, required=False)
        if kind in KINDS_REQUIRING_UNBLOCKS and not gain:
            raise CoordinationError(f"State what resolving this {kind} unblocks: the expected gain, "
                                    "and for a request what you do without it.")
        effort = _effort(effort_minutes)
        target = _link(link)
        due = timestamp(due_at, "Due time")
        label = _text(project, "Project", MAX_PROJECT, required=False)
        key = _text(request_id, "Request ID", MAX_REQUEST_ID, required=False)
        if supersedes is not None and (not isinstance(supersedes, int) or isinstance(supersedes, bool) or supersedes <= 0):
            raise CoordinationError("supersedes must be the ID of your own open ask.")
        self.store.get_session(session_id)
        # Compare titles before the write scope; the scope only confirms the match is still open.
        title = normalized_title(text)

        def same_title(db):
            owned, values = _owned_clause(session_id, self.role_schema(db))
            rows = [row for row in db.execute(
                "SELECT a.* FROM asks a WHERE a.status = 'open' AND " + owned, values)
                if row["id"] != supersedes and normalized_title(row["question"]) == title]
            return [record["id"] for record in _records(db, rows, session_id)]
        with self.store.reading(), self.store._connection() as db:
            role_seen, matches = filing_role(db, session_id), same_title(db)
        now = self.store.clock()
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            role_id = filing_role(db, session_id)
            if role_id != role_seen:
                matches = same_title(db)  # The caller's role changed since the comparison; repeat it.
            if key is not None:
                replayed = db.execute("SELECT * FROM asks WHERE session_id = ? AND request_id = ?",
                                      (session_id, key)).fetchone()
                if replayed is None and role_id is not None:
                    replayed = db.execute("""SELECT * FROM asks WHERE role_id = ? AND request_id = ? AND status = 'open'
                        ORDER BY id LIMIT 1""", (role_id, key)).fetchone()
                if replayed is not None:
                    return {**_records(db, [replayed])[0], "existing": True}
            if supersedes is not None:
                earlier = db.execute("SELECT * FROM asks WHERE id = ?", (supersedes,)).fetchone()
                if earlier is None:
                    raise CoordinationError(f"Ask {supersedes} is not yours.")
                _authorize(db, supersedes, earlier, session_id)
                if _status(earlier) != "open":
                    raise CoordinationError(f"Ask {supersedes} is already {_status(earlier)}.")
            if matches:
                duplicate = db.execute("SELECT * FROM asks WHERE status = 'open' AND id IN ("
                                       + ",".join("?" * len(matches)) + ") ORDER BY id LIMIT 1", matches).fetchone()
                if duplicate is not None:
                    return {**_records(db, [duplicate])[0], "existing": True}
            if supersedes is not None:
                db.execute("UPDATE asks SET status = 'withdrawn', withdrawn_at = ?, updated_at = ? WHERE id = ?",
                           (now, now, supersedes))
            cursor = db.execute("""INSERT INTO asks (session_id, kind, question, options_json, blocking, context,
                unblocks, effort_minutes, link, due_at, project, request_id, status, supersedes, created_at, updated_at,
                fields_json, role_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)""",
                (session_id, kind, text, json.dumps(choices), int(blocking), why, gain, effort, target, due,
                 label, key, supersedes, now, now, fields_json, role_id))
            row = db.execute("SELECT * FROM asks WHERE id = ?", (cursor.lastrowid,)).fetchone()
            return _records(db, [row])[0]

    def resolve(self, ask_id: Any, resolution: Any, *, option: Any = None, answer: Any = None,
                note: Any = None, values: Any = None) -> dict[str, Any]:
        """Record the user's resolution and deliver it as an ordinary inbox message to the ask's owner.

        A role's ask goes to the role's holder at this moment. While the role has
        no live holder the resolution is recorded and held for the next holder.
        """
        current = self.get(ask_id)
        if current["status"] != "open":
            raise CoordinationError(f"Ask {ask_id} is already {current['status']}.")
        allowed = allowed_resolutions(current["kind"])
        if resolution not in allowed:
            raise CoordinationError(f"Ask {ask_id} is {'an' if current['kind'][0] == 'a' else 'a'} {current['kind']}; "
                                    "resolve it with " + ", ".join(allowed[:-1]) + f" or {allowed[-1]}.")
        remark = _text(note, "Note", MAX_NOTE, required=False)
        from .ask_fields import validate_values, values_summary
        typed = None
        if values is not None or (current["fields"] is not None and resolution == ANSWERED):
            typed = validate_values(current["fields"], values if values is not None else {}, require=resolution != DISMISSED)
        text = None
        if resolution == ANSWERED:
            if typed is not None and (answer is None or isinstance(answer, str) and not answer.strip()) and option is None:
                answer = values_summary(current["fields"], typed)[:MAX_ANSWER]
            if (answer is None) == (option is None):
                raise CoordinationError("Provide exactly one of answer (free text) or option.")
            if option is not None:
                text = _text(option, "Option", MAX_OPTION, required=True)
                if text not in current["options"]:
                    raise CoordinationError(f"Option {text!r} is not one of the offered choices.")
            else:
                text = _text(answer, "Answer", MAX_ANSWER, required=True)
        else:
            if option is not None or answer is not None and typed is None:
                raise CoordinationError("An answer or option applies to an answered decision; use note for other resolutions.")
            if typed is not None:
                text = _text(answer, "Answer", MAX_ANSWER, required=False) or values_summary(current["fields"], typed)[:MAX_ANSWER]
        values_json = json.dumps(typed, ensure_ascii=False, allow_nan=False) if typed is not None else None
        body = resolution_message({**current, "resolution": resolution, "answer": text, "note": remark}, values_json)
        now = self.store.clock()
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
            if row["status"] != "open":
                raise CoordinationError(f"Ask {ask_id} is already {_status(row)}.")
            roles = role_holders(db, [_role_id(row)])
            owner, message_id = _owner(row, roles), None
            if owner is not None:
                header = _held_header(row, roles, owner)
                # Self-addressed so delivery, wake, and hook paths need no new sender kind.
                message, _ = self.store._insert_message(
                    db, sender_session_id=owner, recipient_session_id=owner,
                    body=f"{header}\n\n{body}" if header else body, classification="action_required",
                    thread_id=message_thread(ask_id, row["session_id"], owner), reply_required=False, now=now)
                message_id = message["id"]
            db.execute("""UPDATE asks SET status = 'resolved', resolution = ?, answer = ?, note = ?,
                answer_message_id = ?, resolved_at = ?, answered_at = ?, snoozed_until = NULL, updated_at = ?, values_json = ?
                WHERE id = ?""", (resolution, text, remark, message_id, now,
                                  now if resolution == ANSWERED else None, now, values_json, ask_id))
            saved = db.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
            return _record(saved, roles)

    def reopen(self, ask_id: Any) -> dict[str, Any]:
        """Return a dismissed ask to the queue and leave a note in its owning thread.

        An ask filed during its asker's tenure of a role returns as that role's
        ask. While the role has no live holder no note is left.
        """
        _positive_id(ask_id, "Ask ID must be a positive integer.")
        now = self.store.clock()
        with self.store.database_operation("ask_reopen", priority="foreground"), self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
            if row is None:
                raise CoordinationError(f"Unknown ask: {ask_id}.")
            if row["status"] != "resolved" or row["resolution"] != DISMISSED:
                outcome = row["resolution"] or row["status"]
                raise CoordinationError(f"Only dismissed asks can be reopened. Ask {ask_id} is {outcome}.")
            role_id = _role_id(row)
            if role_id is None and self.role_schema(db):
                role_id = role_at(db, row["session_id"], row["created_at"])
            roles = role_holders(db, [role_id])
            if role_id is not None and role_id not in roles:
                raise CoordinationError(f"Ask {ask_id} belonged to a role that no longer exists.")
            owner = row["session_id"] if role_id is None else roles[role_id]["holder"]
            if owner is not None:
                self.store._insert_message(
                    db, sender_session_id=owner, recipient_session_id=owner,
                    body=f"The user reopened your {row['kind']} ask #{ask_id}. It is open and waiting for a resolution.\n\n"
                         f"Ask: {row['question']}",
                    classification="informational", thread_id=message_thread(ask_id, row["session_id"], owner),
                    reply_required=False, now=now)
            db.execute("""UPDATE asks SET status = 'open', resolution = NULL, answer = NULL, note = NULL,
                answer_message_id = NULL, resolved_at = NULL, answered_at = NULL, snoozed_until = NULL,
                values_json = NULL, notification_claimed_at = NULL, updated_at = ? WHERE id = ?""", (now, ask_id))
            if role_id is not None and _role_id(row) is None:
                db.execute("UPDATE asks SET role_id = ? WHERE id = ?", (role_id, ask_id))
            saved = db.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
            return _record(saved, roles)

    def answer(self, ask_id: Any, *, answer: Any = None, option: Any = None) -> dict[str, Any]:
        """Answer a decision; the form used before kinds existed."""
        if (answer is None) == (option is None):
            raise CoordinationError("Provide exactly one of answer (free text) or option.")
        return self.resolve(ask_id, ANSWERED, answer=answer, option=option)

    def snooze(self, ask_id: Any, until: Any) -> dict[str, Any]:
        """Hide an open ask from the open list until a time; None shows it again.

        Snoozing changes only the asks view. A snoozed blocking ask still marks its thread.
        """
        deadline = timestamp(until, "Snooze time")
        now = self.store.clock()
        if deadline is not None and deadline <= now:
            raise CoordinationError("Snooze time must be in the future.")
        current = self.get(ask_id)
        if current["status"] != "open":
            raise CoordinationError(f"Ask {ask_id} is already {current['status']}.")
        with self.store._connection() as db:
            cursor = db.execute("UPDATE asks SET snoozed_until = ?, updated_at = ? WHERE id = ? AND status = 'open'",
                                (deadline, now, ask_id))
            row = db.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
            if cursor.rowcount != 1:
                raise CoordinationError(f"Ask {ask_id} is already {_status(row)}.")
            return _records(db, [row])[0]

    def reply(self, ask_id: Any, text: Any) -> dict[str, Any]:
        """Record what the user last replied to an open ask without resolving it.

        The reply itself reaches the asking conversation as the user's own message.
        This keeps the mark that every device shows on the ask, and the ask stays open.
        """
        reply = _text(text, "Reply", MAX_NOTE, required=True)
        current = self.get(ask_id)
        if current["status"] != "open":
            raise CoordinationError(f"Ask {ask_id} is already {current['status']}.")
        now = self.store.clock()
        with self.store._connection() as db:
            cursor = db.execute("""UPDATE asks SET reply_text = ?, replied_at = ?, updated_at = ?
                WHERE id = ? AND status = 'open'""", (reply, now, now, ask_id))
            row = db.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
            if cursor.rowcount != 1:
                raise CoordinationError(f"Ask {ask_id} is already {_status(row)}.")
            return _records(db, [row])[0]

    def confirm_owner(self, db, ask_id: int, owner_session_id: str) -> dict[str, Any]:
        """Inside the caller's write transaction: the open ask, when the named conversation owns it now."""
        row = db.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
        if row is None:
            raise CoordinationError(f"Unknown ask: {ask_id}.")
        if _status(row) != "open":
            raise CoordinationError(f"Ask {ask_id} is already {_status(row)}.")
        roles = role_holders(db, [_role_id(row)])
        owner = _owner(row, roles)
        if owner != owner_session_id:
            raise AskOwnerChangedError(ask_id, owner)
        return _record(row, roles)

    def deliver_reply(self, ask_id: Any, text: Any, *, owner_session_id: Any, request_id: Any,
                      submit: Callable[..., dict[str, Any]]) -> dict[str, Any]:
        """Send the user's reply to the conversation that owns an open ask, then record it.

        ``submit(thread_id, body, guard=...)`` submits a user message and runs
        ``guard(db)`` in the transaction that reserves the submission, so a reply
        reaches only the conversation that owns the ask when it is accepted. A
        retry with the same request ID returns the first outcome.
        """
        _positive_id(ask_id, "Ask ID must be a positive integer.")
        reply = _text(text, "Reply", MAX_NOTE, required=True)
        if not isinstance(owner_session_id, str) or not owner_session_id.strip():
            raise CoordinationError("Name the conversation the reply is for with owner_session_id.")
        if not isinstance(request_id, str) or not 1 <= len(request_id.strip()) <= MAX_REPLY_REQUEST_ID:
            raise CoordinationError(f"A reply needs a requestId of 1–{MAX_REPLY_REQUEST_ID} characters.")
        message = reply_reference(self.get(ask_id)) + reply
        def guard(db):
            self.confirm_owner(db, ask_id, owner_session_id)
            first = db.execute("SELECT thread_id FROM ask_reply_requests WHERE ask_id = ? AND request_id = ?",
                               (ask_id, request_id)).fetchone()
            if first is not None and first["thread_id"] != owner_session_id:
                raise CoordinationError("This requestId already carried a reply to another conversation. "
                                        "It is not sent again; use a new requestId.")
            db.execute("""INSERT OR IGNORE INTO ask_reply_requests (ask_id, request_id, thread_id, created_at)
                VALUES (?, ?, ?, ?)""", (ask_id, request_id, owner_session_id, self.store.clock()))
        submission = submit(owner_session_id, {"message": message, "requestId": request_id}, guard=guard)
        try:
            record = self.reply(ask_id, reply)
        except CoordinationError:
            record = self.get(ask_id)  # Resolved since the reply was accepted; the reply still reached its owner.
        return {**record, "reply_delivery": {"thread_id": owner_session_id, "request_id": request_id,
                                             "queued": bool(isinstance(submission, dict) and submission.get("queued"))}}

    def withdraw(self, ask_id: Any, session_id: str) -> dict[str, Any]:
        """Withdraw an open ask the caller owns now: its own ordinary ask, or any ask of the role it holds."""
        _positive_id(ask_id, "Ask ID must be a positive integer.")
        now = self.store.clock()
        with self.store.database_operation("ask_withdraw", priority="foreground"), self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
            if row is None:
                raise CoordinationError(f"Unknown ask: {ask_id}.")
            roles = _authorize(db, ask_id, row, session_id)
            if _status(row) == "withdrawn":
                return _record(row, roles)
            if _status(row) != "open":
                raise CoordinationError(f"Ask {ask_id} is already {_status(row)}.")
            db.execute("UPDATE asks SET status = 'withdrawn', withdrawn_at = ?, updated_at = ? WHERE id = ? AND status = 'open'",
                       (now, now, ask_id))
            return _record(db.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone(), roles)

    def poll(self, ask_id: Any, session_id: str) -> dict[str, Any]:
        """One wait step for the ask's owner; a resolution addressed to it counts as retrieved."""
        current = self.get(ask_id)
        if current["owner_session_id"] != session_id:
            with self.store.reading(), self.store._connection() as db:
                row = db.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
                raise CoordinationError(_refusal(ask_id, row, role_holders(db, [_role_id(row)])))
        if current["status"] == "open":
            self.store.touch(session_id)
        elif current["status"] == "resolved" and current["answer_message_id"]:
            with self.store.reading(), self.store._connection() as db:
                addressed = db.execute("SELECT 1 FROM messages WHERE id = ? AND recipient_session_id = ?",
                                       (current["answer_message_id"], session_id)).fetchone()
            if addressed:
                self.store.record_message_retrieval(session_id, current["answer_message_id"])
        return current

    def claim_notification(self, ask_id: int) -> bool:
        """Atomically claim the one desktop/push alert for an open blocking ask."""
        now = self.store.clock()
        with self.store._connection() as db:
            cursor = db.execute("""UPDATE asks SET notification_claimed_at = ? WHERE id = ? AND status = 'open'
                AND blocking = 1 AND notification_claimed_at IS NULL""", (now, ask_id))
        return cursor.rowcount == 1

    def wait(self, ask_id: int, session_id: str, *, timeout_seconds: float | None = None,
             poll_interval_seconds: float = DEFAULT_POLL_SECONDS,
             sleep: Callable[[float], None] | None = None) -> dict[str, Any]:
        """Block until the ask leaves the open state; the direct resolution records message delivery."""
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise CoordinationError("Wait timeout must be a positive number of seconds.")
        sleep = time.sleep if sleep is None else sleep
        deadline = None if timeout_seconds is None else self.store.clock() + timeout_seconds
        current = self.poll(ask_id, session_id)
        while current["status"] == "open":
            if deadline is not None:
                remaining = deadline - self.store.clock()
                if remaining <= 0:
                    return {**current, "timed_out": True}
                sleep(min(poll_interval_seconds, remaining))
            else:
                sleep(poll_interval_seconds)
            current = self.poll(ask_id, session_id)
        return {**current, "timed_out": False}
