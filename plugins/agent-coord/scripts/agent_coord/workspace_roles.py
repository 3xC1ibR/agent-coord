"""Workspace roles and supervisor succession.

A role is a user-named position in a workspace, such as a lead, held by at most
one session. A session holds at most one role per workspace, so the agents it
supervises are that role's agents. Appointing a holder moves the previous
holder's agents to it: idle agents immediately, busy agents when they become
idle and safe. When a supervisor is closed (or a terminal supervisor ends), its
open agents pass to the next holder of its role, or to the user when there is
none. Agents supervised by the user for a role move to its next holder.

The user or a session can appoint a holder. A session can also create a role
for itself, hand it off, or release it. Asks a holder files belong to its role (see
asks.py); a new holder receives the resolutions held while the role had none.
Otherwise nothing here wakes, resumes or stops an agent.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import uuid

from . import supervision
from .store import CoordinationError
from .supervision import RUNTIME, SESSION, USER
from .workspaces import matches_workspace

MAX_ROLE_NAME = 80


def ensure_schema(db):
    supervision.ensure_schema(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS workspace_roles (
            role_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, name TEXT NOT NULL COLLATE NOCASE,
            holder_session_id TEXT REFERENCES sessions(session_id),
            created_at REAL NOT NULL, updated_at REAL NOT NULL, UNIQUE(workspace, name)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS workspace_roles_holder
            ON workspace_roles(holder_session_id) WHERE holder_session_id IS NOT NULL;
        CREATE TABLE IF NOT EXISTS workspace_role_appointments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, role_id TEXT NOT NULL REFERENCES workspace_roles(role_id),
            from_session_id TEXT, to_session_id TEXT, requester_kind TEXT NOT NULL,
            requester_session_id TEXT, reason TEXT NOT NULL, created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS workspace_role_appointment_receipts (
            requester_session_id TEXT NOT NULL, request_id TEXT NOT NULL,
            appointment_id INTEGER REFERENCES workspace_role_appointments(id) ON DELETE SET NULL,
            arguments TEXT NOT NULL, receipt TEXT NOT NULL,
            PRIMARY KEY (requester_session_id, request_id)
        );
    """)
    if "vacated_duties" not in {row[1] for row in db.execute("PRAGMA table_info(workspace_role_appointments)")}:
        # The continuing duties a holder had when it left the role vacant, as JSON lists of IDs.
        db.execute("ALTER TABLE workspace_role_appointments ADD COLUMN vacated_duties TEXT")
    db.execute("""CREATE INDEX IF NOT EXISTS workspace_role_appointments_from
        ON workspace_role_appointments(from_session_id) WHERE from_session_id IS NOT NULL""")


def _prepare(store):
    # Schema preparation commits and rereads the catalog; do it once per store.
    if getattr(store, "_workspace_roles_prepared", False):
        return
    with store._connection() as db:
        ensure_schema(db)
    store._workspace_roles_prepared = True


def _name(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_ROLE_NAME or "\0" in value:
        raise CoordinationError(f"A role name must contain 1–{MAX_ROLE_NAME} characters.")
    return " ".join(value.split())


def _describe(db, row):
    holder = row["holder_session_id"]
    title = db.execute("SELECT title FROM work_threads WHERE thread_id = ?", (holder,)).fetchone() if holder else None
    return {"role_id": row["role_id"], "workspace": row["workspace"], "name": row["name"],
            "holder_session_id": holder, "holder_title": title[0] if title else None,
            "agent_count": len(supervision.supervised_threads(db, holder)) if holder else 0,
            "user_supervised_count": db.execute("""SELECT COUNT(*) FROM agent_supervisors
                WHERE supervisor_kind = 'user' AND role_id = ?""", (row["role_id"],)).fetchone()[0],
            "pending_move_count": db.execute("SELECT COUNT(*) FROM supervision_pending_moves WHERE role_id = ?",
                                             (row["role_id"],)).fetchone()[0],
            "created_at": row["created_at"], "updated_at": row["updated_at"]}


def _visible(role_workspace, workspace):
    """A role belongs to a workspace that contains, or is contained by, the caller's."""
    return workspace is None or matches_workspace(role_workspace, workspace) or matches_workspace(workspace, role_workspace)


def _role(db, role_id, workspace):
    row = db.execute("SELECT * FROM workspace_roles WHERE role_id = ?", (role_id,)).fetchone()
    if row is None or not _visible(row["workspace"], workspace):
        raise CoordinationError("Role not found in this workspace.")
    return row


def held_role(db, session_id):
    """The role a session holds, or None; read paths never create the schema."""
    if not supervision._exists(db, "workspace_roles"):
        return None
    row = db.execute("SELECT role_id, name FROM workspace_roles WHERE holder_session_id = ?", (session_id,)).fetchone()
    return {"role_id": row["role_id"], "name": row["name"]} if row else None


# A holder usually finishes its handover within minutes of leaving its role.
HANDOVER_GRACE_SECONDS = 3600


def former_holder(db, session_id):
    """The role a retired conversation last left, with that role's current holder, or None.

    Returns {"role_id", "name", "holder_session_id"}; holder_session_id None
    means the role is vacant. Such a conversation is a stale address for its
    role: wakes go to the current holder instead. A conversation that holds a
    role, or that has kept working after its handover while still open (for
    example one that created a role only to appoint someone else), is
    addressed directly. Read paths never create the schema.
    """
    if not session_id or not supervision._exists(db, "workspace_role_appointments"):
        return None
    row = db.execute("""SELECT a.role_id, a.created_at, r.name, r.holder_session_id FROM workspace_role_appointments a
        JOIN workspace_roles r ON r.role_id = a.role_id
        WHERE a.from_session_id = ? ORDER BY a.id DESC LIMIT 1""", (session_id,)).fetchone()
    if row is None or held_role(db, session_id):
        return None
    if not supervision.retired(db, session_id) and _active_since(db, session_id, row["created_at"] + HANDOVER_GRACE_SECONDS):
        return None
    return {"role_id": row["role_id"], "name": row["name"], "holder_session_id": row["holder_session_id"]}


def _active_since(db, session_id, after):
    """Whether an open conversation completed a turn, or a live terminal session was seen, after a time."""
    if supervision.is_browser_session(db, session_id):
        latest = db.execute("SELECT completed_at FROM turn_completions WHERE thread_id = ? ORDER BY id DESC LIMIT 1",
                            (session_id,)).fetchone() if supervision._exists(db, "turn_completions") else None
        return bool(latest) and latest[0] > after
    seen = db.execute("SELECT last_seen_at FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    return bool(seen) and seen["last_seen_at"] is not None and seen["last_seen_at"] > after


def find_role(db, name, directory):
    """Read-only: the role a working directory refers to by name, as (row, None) or (None, reason).

    The nearest role workspace that contains the directory wins. Otherwise one
    role in a workspace beneath the directory is accepted; several are ambiguous.
    """
    name = _name(name)
    rows = []
    if supervision._exists(db, "workspace_roles"):
        rows = [row for row in db.execute("SELECT * FROM workspace_roles WHERE name = ?", (name,))
                if _visible(row["workspace"], directory)]
    containing = [row for row in rows if directory is not None and matches_workspace(directory, row["workspace"])]
    if containing:
        return max(containing, key=lambda row: len(Path(row["workspace"]).expanduser().resolve().parts)), None
    if len(rows) == 1:
        return rows[0], None
    if rows:
        location = "in local workspaces" if directory is None else f"beneath {directory}"
        return None, f"Several roles named {name!r} exist {location}."
    location = "in local workspaces" if directory is None else f"in the workspace of {directory}"
    return None, f"Role {name!r} does not exist {location}."


def list_roles(store, workspace):
    _prepare(store)
    with store.reading(), store._connection() as db:
        rows = db.execute("SELECT * FROM workspace_roles ORDER BY name COLLATE NOCASE, role_id").fetchall()
        return {"data": [_describe(db, row) for row in rows if _visible(row["workspace"], workspace)]}


def create_role(store, *, workspace, name, requester_kind, requester_session=None):
    """Create a vacant role; a session creating one for itself becomes its holder."""
    name = _name(name)
    if requester_kind not in {USER, SESSION}:
        raise CoordinationError("Roles are created by the user or by a session for itself.")
    _prepare(store)
    with store._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        for row in db.execute("SELECT workspace FROM workspace_roles WHERE name = ?", (name,)):
            if _visible(row["workspace"], workspace):
                raise CoordinationError(f"A role named {name!r} already exists in this workspace.")
        now, role_id = store.clock(), str(uuid.uuid4())
        db.execute("""INSERT INTO workspace_roles (role_id, workspace, name, holder_session_id, created_at, updated_at)
            VALUES (?, ?, ?, NULL, ?, ?)""", (role_id, workspace, name, now, now))
        if requester_kind == SESSION:
            _appoint(store, db, role_id=role_id, holder=requester_session, requester_kind=SESSION,
                     requester_session=requester_session, reason="Created the role for itself.", workspace=workspace)
        return _describe(db, db.execute("SELECT * FROM workspace_roles WHERE role_id = ?", (role_id,)).fetchone())


def appoint(store, *, role_id, holder, requester_kind, requester_session=None, reason=None, workspace=None):
    """Make a session the holder of a role, or vacate it with holder None.

    Used by the app and by the holder's transfer and release commands.
    """
    if requester_kind not in {USER, SESSION}:
        raise CoordinationError("Invalid role appointment requester.")
    reason = reason or ("Appointed by the user." if requester_kind == USER else "Handed off by the previous holder.")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
        raise CoordinationError("Reason must be nonempty text of at most 2000 characters.")
    _prepare(store)
    with store._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        role = _role(db, role_id, workspace)
        if requester_kind == SESSION and (not requester_session or requester_session != role["holder_session_id"]):
            raise CoordinationError("Only the role's current holder can transfer or release their role.")
        result = _appoint(store, db, role_id=role_id, holder=holder, requester_kind=requester_kind,
                          requester_session=requester_session, reason=reason, workspace=workspace)
        return {**_describe(db, db.execute("SELECT * FROM workspace_roles WHERE role_id = ?", (role_id,)).fetchone()),
                **result}


def appoint_named(store, *, name, holder, requester, reason, directory, request_id=None):
    """Appoint a live session to a named role in the caller's workspace and commit its receipt with the change.

    Any live session in the role's workspace may appoint any live session in that
    workspace. Only that role's continuing duties move: the current holder's, or
    for a vacancy, those its last holder had when it left. A schedule moves only
    when it would run with the same permissions, and a duty that is mid-delivery
    or under review stays with its holder and is reported as kept.
    """
    name = _name(name)
    directory = str(Path(directory).expanduser().resolve())
    request_id = request_id if request_id is not None else str(uuid.uuid4())
    for value, label in ((reason, "Reason"), (request_id, "Request ID")):
        if not isinstance(value, str) or not value.strip() or len(value) > 2000 or "\0" in value:
            raise CoordinationError(f"{label} must be nonempty text of at most 2000 characters.")
    if not requester or not holder:
        raise CoordinationError("A caller session and a holder are required.")
    arguments = json.dumps([name, directory, holder, reason])
    _prepare(store)

    with store.database_operation("roles.appoint"), store._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("""SELECT arguments, receipt FROM workspace_role_appointment_receipts
            WHERE requester_session_id=? AND request_id=?""", (requester, request_id)).fetchone()
        if existing:
            if existing["arguments"] != arguments:
                raise CoordinationError("This request ID belongs to a different role appointment.")
            return json.loads(existing["receipt"])
        supervision._session(db, requester, "Caller", None)
        if supervision.retired(db, requester):
            raise CoordinationError("A closed or ended caller cannot appoint a role holder.")
        role, problem = find_role(db, name, directory)
        if problem:
            raise CoordinationError(problem)
        # The caller and the holder must both work in the role's workspace.
        supervision._session(db, requester, "Caller", role["workspace"])
        role_id, previous = role["role_id"], role["holder_session_id"]
        source, only = previous, None
        if source is None:
            vacancy = db.execute("""SELECT from_session_id, vacated_duties FROM workspace_role_appointments
                WHERE role_id=? ORDER BY id DESC LIMIT 1""", (role_id,)).fetchone()
            # A former holder may already be performing these duties in another role.
            if vacancy and vacancy["from_session_id"] and not held_role(db, vacancy["from_session_id"]):
                source = vacancy["from_session_id"]
                only = json.loads(vacancy["vacated_duties"]) if vacancy["vacated_duties"] else _NO_DUTIES
        result = _appoint(store, db, role_id=role_id, holder=holder, requester_kind=SESSION,
                          requester_session=requester, reason=reason, workspace=role["workspace"])
        now = store.clock()
        moved, kept = (move_continuing_duties(db, source, holder, now, only=only)
                       if source and source != holder else ({}, {}))
        appointment_id = db.execute("SELECT max(id) FROM workspace_role_appointments WHERE role_id=?",
                                    (role_id,)).fetchone()[0]
        for recipient in dict.fromkeys((previous, source, holder)):
            if recipient:
                store._insert_message(db, sender_session_id=recipient, recipient_session_id=recipient,
                    body=json.dumps({"event": "role_appointed", "role": role["name"], "from_session_id": previous,
                                     "to_session_id": holder, "duty_source_session_id": source,
                                     "requester_session_id": requester, "reason": reason,
                                     "moved_duties": moved, "kept_duties": kept}),
                    classification="informational", reply_required=False, now=now,
                    thread_id=f"role-appointment:{appointment_id}:{recipient}")
        receipt = {**_describe(db, db.execute("SELECT * FROM workspace_roles WHERE role_id=?", (role_id,)).fetchone()),
                   **result, "request_id": request_id, "moved_duties": moved, "kept_duties": kept}
        db.execute("""INSERT INTO workspace_role_appointment_receipts
            (requester_session_id, request_id, appointment_id, arguments, receipt) VALUES (?, ?, ?, ?, ?)""",
            (requester, request_id, appointment_id, arguments, json.dumps(receipt)))
        return receipt


_NO_DUTIES = {"schedules": [], "jobs": [], "subscriptions": [], "review_watches": []}
_ACTIVE_JOB = ('queued', 'starting', 'running')


def _execution_profile(db, thread):
    """(client, permission mode) a self-targeted schedule would run with, or None for a non-app session."""
    if not supervision._exists(db, "browser_sessions"):
        return None
    columns = {row[1] for row in db.execute("PRAGMA table_info(browser_sessions)")}
    if not {"client", "yolo", "permission_mode"} <= columns:
        return None
    row = db.execute("SELECT client, yolo, permission_mode FROM browser_sessions WHERE thread_id=?",
                     (thread,)).fetchone()
    if row is None:
        return None
    from .permission_modes import selected_mode
    return row["client"], selected_mode(dict(row))


def _undelivered(db, owner, subscription_id):
    """Undelivered completion messages of a subscription to its owner, with whether any delivery has begun."""
    rows = db.execute("""SELECT m.id,
            EXISTS (SELECT 1 FROM message_delivery_attempts WHERE message_id=m.id)
            OR EXISTS (SELECT 1 FROM message_wake_attempts WHERE message_id=m.id) AS started
        FROM messages m WHERE m.recipient_session_id=:owner AND m.delivered_at IS NULL AND m.suppressed_at IS NULL
        AND m.id IN (SELECT message_id FROM event_subscriptions WHERE id=:subscription
                     UNION SELECT message_id FROM event_subscription_items WHERE subscription_id=:subscription)
        ORDER BY m.id""", {"owner": owner, "subscription": subscription_id}).fetchall()
    return [row["id"] for row in rows], any(row["started"] for row in rows)


def _review_unsettled(db, watch):
    """A watch whose review evidence about its current target is incomplete must not be retargeted."""
    if db.execute("SELECT 1 FROM sidecar_reviews WHERE watch_id=? AND completed_at IS NULL", (watch["id"],)).fetchone():
        return True
    if db.execute("""SELECT 1 FROM messages WHERE thread_id GLOB 'event:sidecar:' || ? || ':intervention:*'
            AND delivered_at IS NULL AND suppressed_at IS NULL""", (watch["id"],)).fetchone():
        return True
    from .sidecars import SidecarRuntime
    position = SidecarRuntime._completion_cursors(db, watch["target_id"], watch["cursor"] or 0,
                                                  include_silent=bool(watch["include_silent"]))
    return bool(position["reviewable_cursor"])


def live_duties(db, source):
    """IDs of the continuing duties a session owns, before permission or delivery-state exclusions."""
    duties = {key: [] for key in _NO_DUTIES}
    if supervision._exists(db, "scheduled_prompts"):
        duties["schedules"] = [row[0] for row in db.execute("""SELECT id FROM scheduled_prompts
            WHERE (creator_session_id=:old OR target_thread_id=:old)
              AND (state IN ('scheduled','waiting','paused') OR recurrence_status IN ('active','paused'))
            ORDER BY id""", {"old": source})]
    if supervision._exists(db, "event_subscriptions"):
        duties["subscriptions"] = [row[0] for row in db.execute("""SELECT s.id FROM event_subscriptions s
            WHERE s.owner_session_id=:old AND (s.state='pending' OR EXISTS (SELECT 1 FROM messages m
                WHERE m.recipient_session_id=:old AND m.delivered_at IS NULL AND m.suppressed_at IS NULL
                AND m.id IN (SELECT s.message_id UNION SELECT message_id FROM event_subscription_items
                             WHERE subscription_id=s.id)))
            ORDER BY s.created_at, s.id""", {"old": source})]
    if supervision._exists(db, "jobs"):
        watched = set()
        if duties["subscriptions"]:
            watched = {row[0] for row in db.execute(
                "SELECT job_id FROM event_subscription_items WHERE kind='job' AND subscription_id IN (SELECT value FROM "
                "json_each(?))", (json.dumps(duties["subscriptions"]),))}
        duties["jobs"] = [row[0] for row in db.execute(
            "SELECT id, state FROM jobs WHERE owner_session_id=? ORDER BY created_at, id", (source,))
            if row[1] in _ACTIVE_JOB or row[0] in watched]
    if supervision._exists(db, "sidecar_watches"):
        duties["review_watches"] = [row[0] for row in db.execute("""SELECT id FROM sidecar_watches
            WHERE (target_id=? OR owner_id=?) AND state NOT IN ('detached','complete') ORDER BY id""",
            (source, source))]
    return duties


def move_continuing_duties(db, source, target, now, *, only=None, messages=True):
    """Move live role duties without retiring the previous holder; return (moved, kept).

    only restricts the move to duties recorded when a role became vacant. A
    self-targeted schedule moves only to a conversation with the same execution
    permissions. A subscription moves with its jobs and undelivered completion
    messages, and stays with all of them when a delivery has already begun.
    A review watch with an unfinished review of its target stays. Kept duties
    remain with the source and are reported. messages=False leaves message
    routing to a caller that moves every pending message itself.
    """
    candidates = live_duties(db, source)
    allowed = {key: set(only.get(key, [])) if only is not None else None for key in _NO_DUTIES}
    selected = {key: [i for i in ids if allowed[key] is None or i in allowed[key]] for key, ids in candidates.items()}
    moved = {"schedules": [], "jobs": [], "subscriptions": [], "messages": [], "review_watches": []}
    kept = {"schedules": [], "subscriptions": [], "review_watches": []}
    parameters = {"old": source, "new": target, "now": now}

    same_permissions = (_execution_profile(db, source) is not None
                        and _execution_profile(db, source) == _execution_profile(db, target))
    schedules = []
    for schedule_id in selected["schedules"]:
        targeted = db.execute("SELECT target_thread_id=? FROM scheduled_prompts WHERE id=?",
                              (source, schedule_id)).fetchone()[0]
        (kept["schedules"] if targeted and not same_permissions else schedules).append(schedule_id)
    if schedules:
        moved["schedules"] = [row[0] for row in db.execute("""UPDATE scheduled_prompts SET
            creator_session_id=CASE WHEN creator_session_id=:old THEN :new ELSE creator_session_id END,
            target_thread_id=CASE WHEN target_thread_id=:old THEN :new ELSE target_thread_id END,
            thread_id=CASE WHEN target_thread_id=:old AND state IN ('waiting','scheduled','paused')
                           THEN :new ELSE thread_id END,
            version=version+1, updated_at=:now
            WHERE id IN (SELECT value FROM json_each(:ids)) RETURNING id""",
            {**parameters, "ids": json.dumps(schedules)})]

    # A subscription, the jobs it watches and its completion messages move together.
    held_jobs, pending_messages = set(), []
    for subscription_id in candidates["subscriptions"]:
        message_ids, started = _undelivered(db, source, subscription_id)
        jobs = {row[0] for row in db.execute("""SELECT job_id FROM event_subscription_items
            WHERE subscription_id=? AND kind='job'""", (subscription_id,))}
        if subscription_id not in selected["subscriptions"] or started:
            held_jobs |= jobs
            if subscription_id in selected["subscriptions"]:
                kept["subscriptions"].append(subscription_id)
            continue
        moved["subscriptions"].append(subscription_id)
        pending_messages += message_ids
    if moved["subscriptions"]:
        db.execute("""UPDATE event_subscriptions SET owner_session_id=:new,
            cwd=(SELECT cwd FROM sessions WHERE session_id=:new), updated_at=:now
            WHERE id IN (SELECT value FROM json_each(:ids))""", {**parameters, "ids": json.dumps(moved["subscriptions"])})
    if messages and pending_messages:
        db.execute("UPDATE messages SET recipient_session_id=? WHERE id IN (SELECT value FROM json_each(?))",
                   (target, json.dumps(pending_messages)))
        moved["messages"] = pending_messages
    watched = set()
    if moved["subscriptions"]:
        watched = {row[0] for row in db.execute("""SELECT job_id FROM event_subscription_items WHERE kind='job'
            AND subscription_id IN (SELECT value FROM json_each(?))""", (json.dumps(moved["subscriptions"]),))}
    jobs = [job for job in candidates["jobs"] if job not in held_jobs and (job in watched or job in selected["jobs"])]
    if jobs:
        moved["jobs"] = [row[0] for row in db.execute("""UPDATE jobs SET owner_session_id=:new
            WHERE owner_session_id=:old AND id IN (SELECT value FROM json_each(:ids)) RETURNING id""",
            {**parameters, "ids": json.dumps(jobs)})]
        moved["jobs"].sort(key=jobs.index)

    # An active sidecar cannot itself own or be the target of a watch.
    if selected["review_watches"] and not db.execute("""SELECT 1 FROM sidecar_watches WHERE sidecar_id=?
            AND state NOT IN ('detached','complete')""", (target,)).fetchone():
        watches = []
        for watch in db.execute("SELECT * FROM sidecar_watches WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
                                (json.dumps(selected["review_watches"]),)).fetchall():
            (kept["review_watches"] if watch["target_id"] == source and _review_unsettled(db, watch)
             else watches).append(watch["id"])
        if watches:
            moved["review_watches"] = [row[0] for row in db.execute("""UPDATE sidecar_watches SET
                target_id=CASE WHEN target_id=:old THEN :new ELSE target_id END,
                owner_id=CASE WHEN owner_id=:old THEN :new ELSE owner_id END,
                last_turn_id=CASE WHEN target_id=:old THEN NULL ELSE last_turn_id END
                WHERE id IN (SELECT value FROM json_each(:ids)) RETURNING id""",
                {**parameters, "ids": json.dumps(watches)})]
            moved["review_watches"].sort(key=watches.index)
    if not messages:
        del moved["messages"]
    return moved, kept


def delete_role(store, *, role_id, workspace=None):
    """User-only: vacate the role and settle its open asks first; its user-supervised agents stay with the user."""
    _prepare(store)
    with store._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        role = _role(db, role_id, workspace)
        if role["holder_session_id"]:
            raise CoordinationError("Vacate the role before deleting it.")
        if store.asks.role_schema(db):
            count = db.execute("SELECT COUNT(*) FROM asks WHERE role_id = ? AND status = 'open'", (role_id,)).fetchone()[0]
            if count:
                raise CoordinationError(f"The role has {count} open ask{'s' if count > 1 else ''}. "
                                        "Resolve or dismiss them in the Queue before deleting it.")
        db.execute("UPDATE agent_supervisors SET role_id = NULL WHERE role_id = ?", (role_id,))
        db.execute("UPDATE supervision_pending_moves SET role_id = NULL WHERE role_id = ?", (role_id,))
        db.execute("DELETE FROM workspace_role_appointments WHERE role_id = ?", (role_id,))
        db.execute("DELETE FROM workspace_roles WHERE role_id = ?", (role_id,))
        return {"role_id": role_id, "deleted": True}


def _appoint(store, db, *, role_id, holder, requester_kind, requester_session, reason, workspace):
    role = db.execute("SELECT * FROM workspace_roles WHERE role_id = ?", (role_id,)).fetchone()
    previous = role["holder_session_id"]
    if holder == previous:
        raise CoordinationError("That session already holds this role." if holder else "The role is already vacant.")
    if holder is not None:
        supervision._session(db, holder, "Holder", workspace)
        if supervision.retired(db, holder):
            raise CoordinationError("A closed or ended session cannot hold a role.")
        from . import role_succession
        # A prepared replacement gains authority only when its succession commits.
        if requester_kind != RUNTIME and role_succession.unavailable(db, holder):
            raise CoordinationError("That conversation is being prepared as a role successor and cannot hold a role yet.")
    now = store.clock()
    other = db.execute("SELECT role_id FROM workspace_roles WHERE holder_session_id = ?", (holder,)).fetchone() \
        if holder is not None else None
    if other and not (requester_kind == USER or holder == requester_session):
        raise CoordinationError("That session already holds another role; only the user or that session can change it.")
    if other:
        # A session holds one role. Its agents stay with it and now belong to the new role.
        db.execute("UPDATE workspace_roles SET holder_session_id = NULL, updated_at = ? WHERE role_id = ?",
                   (now, other["role_id"]))
        db.execute("""INSERT INTO workspace_role_appointments (role_id, from_session_id, to_session_id, requester_kind,
            requester_session_id, reason, created_at) VALUES (?, ?, NULL, ?, ?, ?, ?)""",
            (other["role_id"], holder, requester_kind, requester_session, "The holder took another role.", now))
    db.execute("UPDATE workspace_roles SET holder_session_id = ?, updated_at = ? WHERE role_id = ?", (holder, now, role_id))
    vacated = json.dumps(live_duties(db, previous)) if holder is None and previous else None
    db.execute("""INSERT INTO workspace_role_appointments (role_id, from_session_id, to_session_id, requester_kind,
        requester_session_id, reason, created_at, vacated_duties) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (role_id, previous, holder, requester_kind, requester_session, reason, now, vacated))
    if holder is not None:
        from .asks import deliver_held
        deliver_held(store, db, role_id=role_id)
    agents = []
    if previous:
        agents += [(thread_id, previous) for thread_id in supervision.supervised_threads(db, previous)]
    if holder is not None:
        # Vacating leaves agents that already wait with the user for this role where they are.
        agents += [(row[0], None) for row in db.execute("""SELECT thread_id FROM agent_supervisors
            WHERE supervisor_kind = 'user' AND role_id = ?""", (role_id,))]
    requester = requester_session if requester_kind == SESSION else None
    moved, deferred, kept = _rehome(store, db, agents, target=holder, role_id=role_id, mode="appointment",
                                    requester=requester, requester_kind=requester_kind, reason=reason)
    # Busy agents already waiting for this role follow its current holder when they move.
    return {"moved_thread_ids": moved, "deferred_thread_ids": deferred, "kept_thread_ids": kept}


def _rehome(store, db, agents, *, target, role_id, mode, requester, requester_kind, reason):
    """Move each (thread, source) now when idle and safe, otherwise record a deferred move."""
    moved, deferred, kept, ready = [], [], [], {}
    for thread_id, source in agents:
        if thread_id == target or (target and supervision.descends_from(db, target, {thread_id})):
            kept.append(thread_id)  # A new holder never supervises itself or an ancestor.
            continue
        waiting = db.execute("SELECT role_id, to_kind FROM supervision_pending_moves WHERE thread_id = ?",
                             (thread_id,)).fetchone()
        if waiting and not role_id and (waiting["role_id"] or waiting["to_kind"] == SESSION):
            # A move already bound for a role or a chosen session wins over passing it to the user.
            kept.append(thread_id)
            continue
        if supervision.blocker(db, thread_id, source):
            _defer(store, db, thread_id, source=source, target=target, role_id=role_id, mode=mode, reason=reason)
            deferred.append(thread_id)
        else:
            ready.setdefault(source, []).append(thread_id)
    for source, thread_ids in ready.items():
        supervision.move(store, db, source=source, target=target, thread_ids=thread_ids, mode=mode,
                         requester=requester or target or source or thread_ids[0], requester_kind=requester_kind,
                         reason=reason, request_id=f"{mode}:{uuid.uuid4()}", role_id=role_id, strict=False)
        moved += thread_ids
    return moved, deferred, kept


def _defer(store, db, thread_id, *, source, target, role_id, mode, reason):
    db.execute("""INSERT INTO supervision_pending_moves (thread_id, from_kind, from_session_id, to_kind,
        to_session_id, role_id, mode, reason, blocker, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
        ON CONFLICT(thread_id) DO UPDATE SET from_kind = excluded.from_kind, from_session_id = excluded.from_session_id,
        to_kind = excluded.to_kind, to_session_id = excluded.to_session_id, role_id = excluded.role_id,
        mode = excluded.mode, reason = excluded.reason""",
        (thread_id, SESSION if source else USER, source, SESSION if target else USER, target, role_id, mode,
         reason, store.clock()))


def assign_supervisor(store, *, thread_id, holder, workspace=None):
    """User-only: make a live session the supervisor of one conversation; a busy agent moves when idle.

    A conversation the user started at top level has no supervising session; the
    user supervises it, so it may be placed under any live session.
    """
    _prepare(store)
    with store._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        supervision._session(db, thread_id, "Agent", workspace)
        supervision._session(db, holder, "Supervisor", workspace)
        if supervision.retired(db, holder):
            raise CoordinationError("A closed or ended session cannot supervise agents.")
        if supervision._archived(db, thread_id):
            raise CoordinationError("Reopen the agent before changing its supervisor.")
        # None means the user supervises: an explicit user record, or no supervising session at all.
        source = supervision.effective_supervisor(db, thread_id)
        if holder == source or holder == thread_id:
            raise CoordinationError("Choose a different supervisor.")
        if supervision.descends_from(db, holder, {thread_id}):
            raise CoordinationError("An agent cannot be supervised by one of its own agents.")
        role = held_role(db, holder)
        role_id, reason = (role["role_id"] if role else None), "Assigned by the user."
        # The user's explicit choice replaces any move this agent was waiting for.
        if supervision.blocker(db, thread_id, source):
            _defer(store, db, thread_id, source=source, target=holder, role_id=role_id, mode="assignment", reason=reason)
            return {"thread_id": thread_id, "supervisor": holder, "moved_thread_ids": [], "deferred_thread_ids": [thread_id]}
        supervision.move(store, db, source=source, target=holder, thread_ids=[thread_id], mode="assignment",
                         requester=holder, requester_kind=USER, reason=reason, request_id=f"assignment:{uuid.uuid4()}",
                         role_id=role_id, strict=False)
        return {"thread_id": thread_id, "supervisor": holder, "moved_thread_ids": [thread_id], "deferred_thread_ids": []}


def _sweep(store, workspace):
    """Once per store: supervisors retired before succession existed still pass on their open agents."""
    if getattr(store, "_workspace_roles_swept", False):
        return
    candidates = []
    with store.reading(), store._connection() as db:
        db.execute("BEGIN")
        supervisors = set()
        if supervision._exists(db, "app_control_requests"):
            supervisors |= {row[0] for row in db.execute("""SELECT DISTINCT sender_session_id FROM app_control_requests
                WHERE operation = 'create' AND status = 'completed' AND thread_id IS NOT NULL""")}
        supervisors |= {row[0] for row in db.execute(
            "SELECT DISTINCT supervisor_session_id FROM agent_supervisors WHERE supervisor_kind = 'session'")}
        for session_id in sorted(supervisors):
            row = db.execute("SELECT cwd FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row and (not workspace or matches_workspace(row["cwd"], workspace)) and supervision.retired(db, session_id) \
                    and supervision.supervised_threads(db, session_id):
                candidates.append(session_id)
    for session_id in candidates:
        with store.database_operation("workspace_roles.retire", priority="background"), store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT cwd FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            if row and (not workspace or matches_workspace(row["cwd"], workspace)) and supervision.retired(db, session_id):
                supervision.record_retirement(db, session_id, store.clock())
    store._workspace_roles_swept = True


def _succeed(store, db, session_id):
    """A retired supervisor's role becomes vacant; its open agents pass to the user for that role."""
    role = held_role(db, session_id)
    if role:
        now = store.clock()
        db.execute("UPDATE workspace_roles SET holder_session_id = NULL, updated_at = ? WHERE role_id = ?",
                   (now, role["role_id"]))
        db.execute("""INSERT INTO workspace_role_appointments (role_id, from_session_id, to_session_id, requester_kind,
            requester_session_id, reason, created_at, vacated_duties) VALUES (?, ?, NULL, ?, NULL, ?, ?, ?)""",
            (role["role_id"], session_id, RUNTIME, "The holder was closed or ended.", now,
             json.dumps(live_duties(db, session_id))))
    agents = [(thread_id, session_id) for thread_id in supervision.supervised_threads(db, session_id)]
    if not agents and not role:
        return 0
    _rehome(store, db, agents, target=None, role_id=role["role_id"] if role else None, mode="succession",
            requester=None, requester_kind=RUNTIME,
            reason=f"Supervisor {session_id} was closed or ended" + (f" while holding {role['name']!r}." if role else "."))
    return 1


def _advance(store, db, pending):
    """Complete one deferred move when its agent is idle and safe; drop it when it no longer applies."""
    thread_id, source = pending["thread_id"], pending["from_session_id"] if pending["from_kind"] == SESSION else None
    current_ok = (supervision.effective_supervisor(db, thread_id) is None if source is None
                  else supervision.effective_supervisor(db, thread_id) == source
                  and not supervision.supervised_by_user(db, thread_id))
    target = pending["to_session_id"] if pending["to_kind"] == SESSION else None
    if pending["role_id"]:
        role = db.execute("SELECT holder_session_id FROM workspace_roles WHERE role_id = ?",
                          (pending["role_id"],)).fetchone()
        target = role["holder_session_id"] if role else target
    if target and supervision.retired(db, target):
        target = None
    reopened = pending["mode"] == "succession" and source is not None and not supervision.retired(db, source)
    if (reopened or not current_ok or supervision._archived(db, thread_id) or target == source
            or (target and supervision.descends_from(db, target, {thread_id}))):
        db.execute("DELETE FROM supervision_pending_moves WHERE thread_id = ?", (thread_id,))
        return
    why = supervision.blocker(db, thread_id, source)
    if why:
        db.execute("UPDATE supervision_pending_moves SET blocker = ? WHERE thread_id = ?", (why, thread_id))
        return
    supervision.move(store, db, source=source, target=target, thread_ids=[thread_id], mode=pending["mode"],
                     requester=target or source or thread_id, requester_kind=RUNTIME, reason=pending["reason"],
                     request_id=f"{pending['mode']}:{uuid.uuid4()}", role_id=pending["role_id"], strict=False)
    return True


def process(store, workspace=None):
    """One succession, deferred-move and held-resolution pass; returns how many records changed."""
    from .asks import deliver_held, held_resolutions
    _prepare(store)
    _sweep(store, workspace)
    with store.reading(), store._connection() as db:
        retirements = [row[0] for row in db.execute("SELECT session_id FROM supervisor_retirements ORDER BY retired_at")]
        pending = [row[0] for row in db.execute("SELECT thread_id FROM supervision_pending_moves ORDER BY created_at")]
        # A holder that kept its role, such as one reopened before its succession ran, still receives them.
        held = held_resolutions(store, db, workspace)
    changed = 0
    if held:
        try:
            with store.database_operation("asks.deliver_held", priority="background"), store._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                changed += deliver_held(store, db, ask_ids=held)
        except Exception:
            logging.getLogger(__name__).exception("Held ask resolution delivery failed")
    for session_id in retirements:
        try:
            with store._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT cwd FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
                if row and workspace and not matches_workspace(row["cwd"], workspace):
                    continue  # Another runtime's workspace owns this succession.
                if row and supervision.retired(db, session_id):
                    changed += _succeed(store, db, session_id)
                db.execute("DELETE FROM supervisor_retirements WHERE session_id = ?", (session_id,))
        except Exception:
            logging.getLogger(__name__).exception("Supervisor succession failed for %s", session_id)
    for thread_id in pending:
        try:
            with store._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM supervision_pending_moves WHERE thread_id = ?", (thread_id,)).fetchone()
                session = db.execute("SELECT cwd FROM sessions WHERE session_id = ?", (thread_id,)).fetchone()
                if row is None or (session and workspace and not matches_workspace(session["cwd"], workspace)):
                    continue
                changed += bool(_advance(store, db, row))
        except Exception:
            logging.getLogger(__name__).exception("Deferred supervision move failed for %s", thread_id)
    return changed
