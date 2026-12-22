"""Replace an app role holder through the owning runtime.

Provider creation cannot participate in SQLite. Reserve the request before
thread/start, remember the returned ID before registration, and never repeat
an ambiguous creation. The empty thread has no authority until the appointment,
all duty changes, the first inbox message and the receipt commit together.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import uuid

from . import instruction_bindings, supervision, workspace_roles
from .navigation import NavigationStore
from .permission_modes import selected_mode
from .store import CoordinationError


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS role_successions (
        request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, role_id TEXT NOT NULL,
        predecessor TEXT NOT NULL, successor TEXT UNIQUE, created_at REAL NOT NULL,
        start_message_id INTEGER, receipt TEXT, snapshot TEXT)""")
    if "snapshot" not in {row[1] for row in db.execute("PRAGMA table_info(role_successions)")}:
        db.execute("ALTER TABLE role_successions ADD COLUMN snapshot TEXT")
    db.execute("""CREATE TABLE IF NOT EXISTS role_reply_destinations (
        message_id INTEGER PRIMARY KEY REFERENCES messages(id), recipient TEXT NOT NULL)""")


def unavailable(db, thread):
    """Prevent fresh work or grants during preparation and after retirement."""
    if not supervision._exists(db, "role_successions"):
        return False
    if db.execute("SELECT 1 FROM role_successions WHERE successor=? AND receipt IS NULL", (thread,)).fetchone():
        return True
    return bool(db.execute("SELECT 1 FROM role_successions WHERE predecessor=? AND receipt IS NOT NULL",
                           (thread,)).fetchone()) and not workspace_roles.held_role(db, thread)


def reply_destination(db, message_id, recipient):
    if supervision._exists(db, "role_reply_destinations"):
        row = db.execute("SELECT recipient FROM role_reply_destinations WHERE message_id=?", (message_id,)).fetchone()
        if row:
            return row[0]
    return recipient


def recover_interrupted_starts(sessions):
    """At exclusive boot retain ambiguous reservations for explicit inbox recovery."""
    with sessions.store._connection() as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("""SELECT r.successor, m.id, m.delivered_at, a.outcome
            FROM role_successions r JOIN messages m ON m.id=r.start_message_id
            JOIN browser_inbox_wake w ON w.thread_id=r.successor
            JOIN message_wake_attempts a ON a.message_id=m.id AND a.session_id=r.successor
            WHERE w.dispatching=1 AND (a.outcome='claimed' OR (a.outcome='sent' AND NOT EXISTS
                (SELECT 1 FROM message_wake_attempts later WHERE later.session_id=w.thread_id
                 AND later.outcome='claimed')))""").fetchall()
        for thread, message_id, delivered, outcome in rows:
            if outcome == "claimed":
                reason = "Runtime stopped during the initial role inbox dispatch."
                if delivered is None:
                    sessions.inbox_wake._save_pause(db, thread, reason, "uncertain", message_id)
                db.execute("""UPDATE message_wake_attempts SET outcome=?, detail=? WHERE message_id=?""",
                           ("failed" if delivered is None else "sent", reason, message_id))
            db.execute("UPDATE browser_inbox_wake SET dispatching=0 WHERE thread_id=?", (thread,))


def pending_start(db, thread_id):
    row = db.execute("""SELECT m.id FROM role_successions r JOIN messages m ON m.id=r.start_message_id
        LEFT JOIN message_wake_attempts a ON a.message_id=m.id
        LEFT JOIN browser_inbox_wake w ON w.thread_id=r.successor
        WHERE r.successor=? AND m.delivered_at IS NULL AND m.suppressed_at IS NULL
        AND (a.outcome IS NULL OR a.outcome='claimed' OR w.paused=1)""", (thread_id,)).fetchone()
    return row[0] if row else None


def _profile(db, thread, *, allow_closed=False):
    row = db.execute("""SELECT b.client,b.cwd,b.model,b.effort,b.yolo,b.permission_mode,b.service_tier,
        b.instruction_revision,w.workspace_project_id,o.repository_id,o.project_id,b.archived,w.attention
        FROM browser_sessions b JOIN work_threads w USING(thread_id)
        LEFT JOIN thread_organization o USING(thread_id)
        WHERE b.thread_id=?""", (thread,)).fetchone()
    if not row or not row["model"]:
        raise CoordinationError("An open app conversation with a resolved model is required.")
    profile = dict(row)
    archived, attention = profile.pop("archived"), profile.pop("attention")
    if not allow_closed and (archived or attention == "archived"):
        raise CoordinationError("The current holder must be an open app conversation.")
    profile["permission_mode"] = selected_mode(profile)
    binding = db.execute("SELECT revision FROM thread_instruction_bindings WHERE thread_id=?", (thread,)).fetchone()
    if (binding[0] if binding else None) != profile["instruction_revision"]:
        raise CoordinationError("Saved instruction binding is inconsistent.")
    observed = db.execute("""SELECT json_extract(permissions_json,'$.effective_mode')
        FROM execution_snapshots WHERE thread_id=?""", (thread,)).fetchone()
    if observed and observed[0] and observed[0] != profile["permission_mode"]:
        raise CoordinationError("Native and requested permissions disagree.")
    return profile


def _idle(db, thread):
    reason = supervision.blocker(db, thread, None)
    if reason:
        raise CoordinationError(f"{thread} cannot move while {reason}.")
    if db.execute("""SELECT 1 FROM execution_snapshots WHERE thread_id=? AND
            (state IN ('running','waiting_approval','waiting_answer') OR pending_json!='[]')""", (thread,)).fetchone():
        raise CoordinationError("The provider still has active work.")
    if db.execute("""SELECT 1 FROM review_runs WHERE (owner_id=? OR critic_id=?)
            AND state IN ('creating','active')""", (thread, thread)).fetchone():
        raise CoordinationError("An interactive review is still active.")
    if db.execute("SELECT 1 FROM browser_inbox_wake WHERE thread_id=? AND paused", (thread,)).fetchone():
        raise CoordinationError("Resolve the paused inbox before moving.")
    if db.execute("""SELECT 1 FROM browser_submission_receipts WHERE thread_id=?
            AND state IN ('accepted','uncertain')""", (thread,)).fetchone():
        raise CoordinationError("Resolve the pending input receipt before moving.")
    if db.execute("""SELECT 1 FROM sessions WHERE session_id=? AND
            (write_scope_json!='[]' OR bead_id IS NOT NULL)""", (thread,)).fetchone():
        raise CoordinationError("Release outstanding work declarations before moving.")
    if supervision._exists(db, "app_control_requests") and db.execute("""SELECT 1 FROM app_control_requests
            WHERE (sender_session_id=? OR thread_id=? OR (operation='sidecar' AND
            json_extract(payload_json,'$.target_id')=?)) AND status NOT IN ('completed','cancelled','failed')""",
            (thread, thread, thread)).fetchone():
        raise CoordinationError("An app request remains outstanding.")


def _source(db, role):
    appointment = db.execute("""SELECT id, from_session_id FROM workspace_role_appointments
        WHERE role_id=? ORDER BY id DESC LIMIT 1""", (role["role_id"],)).fetchone()
    holder = role["holder_session_id"]
    source = holder or (appointment["from_session_id"] if appointment else None)
    if not source or not appointment:
        raise CoordinationError("The role needs a current or previous app conversation to replace.")
    profile = _profile(db, source, allow_closed=holder is None)
    _idle(db, source)
    if pending_start(db, source):
        raise CoordinationError("The previous succession start is still pending.")
    completion = db.execute("SELECT MAX(id) FROM turn_completions WHERE thread_id=?", (source,)).fetchone()[0]
    turn, title = db.execute("SELECT turn_key,title FROM work_threads WHERE thread_id=?", (source,)).fetchone()
    if db.execute("""SELECT 1 FROM scheduled_prompts WHERE (creator_session_id=? OR target_thread_id=?)
            AND state IN ('starting','running','review')""", (source, source)).fetchone():
        raise CoordinationError("A schedule is starting, running or awaiting delivery review.")
    if db.execute("""SELECT 1 FROM messages m WHERE recipient_session_id=? AND delivered_at IS NULL
            AND suppressed_at IS NULL AND (EXISTS (SELECT 1 FROM message_delivery_attempts WHERE message_id=m.id)
            OR EXISTS (SELECT 1 FROM message_wake_attempts WHERE message_id=m.id)
            OR m.thread_id GLOB 'event:sidecar:*:intervention:*')""", (source,)).fetchone():
        raise CoordinationError("An inbox delivery or corrective review is unsettled.")
    if db.execute("""SELECT 1 FROM sidecar_watches w WHERE state NOT IN ('detached','complete')
            AND (sidecar_id=? OR ((target_id=? OR owner_id=?) AND EXISTS
            (SELECT 1 FROM sidecar_reviews WHERE watch_id=w.id AND completed_at IS NULL)))""",
            (source, source, source)).fetchone():
        raise CoordinationError("A review is in progress.")
    from .sidecars import SidecarRuntime
    for watch in db.execute("""SELECT cursor,include_silent FROM sidecar_watches
            WHERE target_id=? AND state NOT IN ('detached','complete')""", (source,)):
        position = SidecarRuntime._completion_cursors(db, source, watch["cursor"],
                                                     include_silent=bool(watch["include_silent"]))
        if position["reviewable_cursor"]:
            raise CoordinationError("The review watch has unprocessed completions.")
    if db.execute("""SELECT 1 FROM supervision_pending_moves
            WHERE from_session_id=? OR to_session_id=?""", (source, source)).fetchone():
        raise CoordinationError("A supervision change is still pending.")
    for child in supervision.supervised_threads(db, source):
        blocker = supervision.blocker(db, child, source)
        if blocker:
            raise CoordinationError(f"Supervised thread {child} cannot move while {blocker}.")
    return {"role_id": role["role_id"], "role_name": role["name"], "holder": holder, "predecessor": source,
            "appointment": appointment["id"], "completion": completion, "turn_key": turn, "title": title,
            "profile": profile}


def _messages(db, source, target, now):
    # Preserve message IDs, sender, reply ancestry and deduplication receipts.
    # A new pair must not reply into a thread shared with the previous holder.
    pending = db.execute("""SELECT id,thread_id FROM messages WHERE recipient_session_id=?
        AND delivered_at IS NULL AND suppressed_at IS NULL AND classification IN ('action_required','deferred')
        ORDER BY id""", (source,)).fetchall()
    exchanges = {}
    for row in pending:
        previous = row["thread_id"]
        if previous not in exchanges:
            # A single untouched exchange can keep its original event or request identity.
            if not db.execute("""SELECT 1 FROM messages WHERE thread_id=? AND id!=? LIMIT 1""",
                              (previous, row["id"])).fetchone():
                exchanges[previous] = previous
            else:
                exchanges[previous] = _new_exchange(db, previous, now)
        db.execute("UPDATE messages SET recipient_session_id=?,thread_id=? WHERE id=?",
                   (target, exchanges[previous], row["id"]))
        db.execute("""UPDATE event_subscription_items SET session_id=? WHERE assignment_message_id=?
            AND session_id=? AND state='pending' AND turn_id IS NULL""", (target, row["id"], source))
    return [row["id"] for row in pending]


def _new_exchange(db, previous, now):
    replacement = ("event:" if previous.startswith("event:") else "message:") + str(uuid.uuid4())
    db.execute("""INSERT INTO message_threads(thread_id,created_at,updated_at,closed_at)
        SELECT ?,?,?,closed_at FROM message_threads WHERE thread_id=?""", (replacement, now, now, previous))
    return replacement


def _assignment_waits(events, db, source, target, now):
    # Exact turns, including the retained turn captured by --session, stay
    # with their original completion. Only unfinished assignment waits move.
    waits = db.execute("""SELECT i.*,s.created_at,s.deadline FROM event_subscription_items i
        JOIN event_subscriptions s ON s.id=i.subscription_id
        WHERE i.session_id=? AND i.kind='assignment' AND i.state='pending' AND s.state='pending'""",
        (source,)).fetchall()
    moved = []
    for item in waits:
        result = events._assignment_outcome(db, item, item["created_at"], item["deadline"], now)
        if result is not None:
            db.execute("""UPDATE event_subscription_items SET state='matched',outcome_json=?
                WHERE subscription_id=? AND id=?""", (json.dumps(result), item["subscription_id"], item["id"]))
        else:
            db.execute("""UPDATE event_subscription_items SET session_id=?,turn_id=NULL
                WHERE subscription_id=? AND id=?""", (target, item["subscription_id"], item["id"]))
            moved.append(item["subscription_id"])
    return moved


def _controllers(db, source, target, now):
    if not supervision._exists(db, "interactive_bindings"):
        return []
    if db.execute("SELECT 1 FROM interactive_bindings WHERE thread_id=? OR sender_id=?", (target, target)).fetchone():
        raise CoordinationError("The replacement has an interactive control binding.")
    threads = [row[0] for row in db.execute("SELECT thread_id FROM interactive_bindings WHERE sender_id=?", (source,))
               if not supervision.retired_supervisor(db, source, row[0])]
    db.executemany("UPDATE interactive_bindings SET sender_id=?,touched_at=? WHERE thread_id=? AND sender_id=?",
                   [(target, now, thread, source) for thread in threads])
    return threads


def _duties(sessions, db, source, target, role_id, now, request):
    store = sessions.store
    moved = {"jobs": [], "interactive_controls": _controllers(db, source, target, now),
             "assignment_waits": _assignment_waits(sessions.event_subscriptions, db, source, target, now)}
    # Route only replies to unanswered requests. Preserve attribution and the
    # exchange's actual participants, even across multiple role replacements.
    moved["reply_destinations"] = [row[0] for row in db.execute("""INSERT INTO role_reply_destinations
        SELECT m.id,:new FROM messages m JOIN message_threads t USING(thread_id)
        LEFT JOIN role_reply_destinations d ON d.message_id=m.id
        WHERE (m.sender_session_id=:old OR d.recipient=:old) AND m.reply_required=1
        AND t.closed_at IS NULL AND m.suppressed_at IS NULL
        AND NOT EXISTS (SELECT 1 FROM messages reply WHERE reply.in_reply_to=m.id)
        ON CONFLICT(message_id) DO UPDATE SET recipient=excluded.recipient RETURNING message_id""",
        {"old": source, "new": target})]
    moved["schedules"] = [row[0] for row in db.execute("""UPDATE scheduled_prompts SET
        creator_session_id=CASE WHEN creator_session_id=:old THEN :new ELSE creator_session_id END,
        target_thread_id=CASE WHEN target_thread_id=:old THEN :new ELSE target_thread_id END,
        thread_id=CASE WHEN target_thread_id=:old AND state IN ('waiting','scheduled','paused')
                       THEN :new ELSE thread_id END,
        version=version+1, updated_at=:now
        WHERE (creator_session_id=:old OR target_thread_id=:old)
          AND (state IN ('scheduled','waiting','paused') OR recurrence_status IN ('active','paused'))
        RETURNING id""", {"old": source, "new": target, "now": now})]
    # A job may have already exited while its subscription has not matched yet.
    if supervision._exists(db, "jobs"):
        moved["jobs"] = [row[0] for row in db.execute("""UPDATE jobs SET owner_session_id=?
            WHERE owner_session_id=? AND (state IN ('queued','starting','running') OR id IN
            (SELECT i.job_id FROM event_subscription_items i JOIN event_subscriptions s ON s.id=i.subscription_id
             LEFT JOIN messages m ON m.id=COALESCE(i.message_id,s.message_id)
             WHERE s.owner_session_id=? AND i.kind='job' AND (s.state='pending' OR
                (m.recipient_session_id=s.owner_session_id AND m.delivered_at IS NULL AND m.suppressed_at IS NULL)))) RETURNING id""",
            (target, source, source))]
    moved["subscriptions"] = [row[0] for row in db.execute("""UPDATE event_subscriptions
        SET owner_session_id=?,updated_at=? WHERE owner_session_id=? AND state='pending' RETURNING id""",
        (target, now, source))]
    moved["review_watches"] = [row[0] for row in db.execute("""UPDATE sidecar_watches SET
        target_id=CASE WHEN target_id=:old THEN :new ELSE target_id END,
        owner_id=CASE WHEN owner_id=:old THEN :new ELSE owner_id END,
        last_turn_id=CASE WHEN target_id=:old THEN NULL ELSE last_turn_id END
        WHERE (target_id=:old OR owner_id=:old) AND state NOT IN ('detached','complete') RETURNING id""",
        {"old": source, "new": target})]
    # Adopt ordinary open asks explicitly. Never rewrite their creator.
    db.execute("UPDATE asks SET role_id=? WHERE session_id=? AND status='open' AND role_id IS NULL",
               (role_id, source))
    moved["open_asks"] = [row[0] for row in db.execute(
        "SELECT id FROM asks WHERE role_id=? AND status='open'", (role_id,))]
    moved["messages"] = _messages(db, source, target, now)
    result = workspace_roles._appoint(store, db, role_id=role_id, holder=target, requester_kind=supervision.RUNTIME,
        requester_session=request.get("requester"), reason=request["reason"], workspace=None)
    if result["kept_thread_ids"] or result["deferred_thread_ids"]:
        raise CoordinationError("Supervision cannot move atomically.")
    moved["supervised_agents"] = result["moved_thread_ids"]
    return moved


def _verify_source(db, snapshot, workspace):
    role = workspace_roles._role(db, snapshot["role_id"], workspace)
    if _source(db, role) != snapshot:
        raise CoordinationError("The role appointment, conversation or settings changed during replacement.")


def _create(sessions, request, fingerprint, snapshot, binding):
    store = sessions.store
    profile, key = snapshot["profile"], request["request_id"]
    settings = {k: v for k, v in profile.items() if k not in {"instruction_revision", "yolo"}}
    if settings["workspace_project_id"] is None:
        del settings["workspace_project_id"]
    settings["name"] = _preparation_name(fingerprint)
    def reserve(_record):
        with store.database_operation("roles.reserve_succession"), store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            _verify_source(db, snapshot, sessions.cwd)
            if db.execute("SELECT 1 FROM role_successions WHERE request_id=?", (key,)).fetchone():
                raise CoordinationError("The request ID belongs to another succession.")
            db.execute("""INSERT INTO role_successions(request_id,fingerprint,role_id,predecessor,created_at,snapshot)
                VALUES (?,?,?,?,?,?)""", (key, fingerprint, snapshot["role_id"], snapshot["predecessor"],
                                            store.clock(), json.dumps(snapshot)))

    def remember(thread):
        with store._connection() as db:
            db.execute("UPDATE role_successions SET successor=? WHERE request_id=?", (thread, key))

    created = sessions.create(settings, on_validated=reserve, on_created=remember, prepared_binding=binding)
    return created["session"]["thread_id"]


def _preparation_name(fingerprint):
    return "Pending role appointment " + fingerprint[:16]


def _generation_title(db, title):
    prefix = title + "-g"
    generations = (row[0][len(prefix):] for row in db.execute(
        "SELECT title FROM work_threads WHERE substr(title,1,?)=? COLLATE NOCASE", (len(prefix), prefix)))
    latest = max((int(value) for value in generations if re.fullmatch(r"[0-9]{1,12}", value)), default=-1)
    return prefix + str(latest + 1)


def _retire(store, db, source, title, now, requester):
    before = store.threads.audited_state(db, source)
    store._clear_scope_requirement_in_connection(db, source, now)
    db.execute("""UPDATE sessions SET name=?, activity='idle', last_seen_at=?, ended_at=COALESCE(ended_at,?)
                  WHERE session_id=?""", (title, now, now, source))
    db.execute("UPDATE browser_sessions SET name=?, archived=1, updated_at=? WHERE thread_id=?", (title, now, source))
    db.execute("""UPDATE work_threads SET title=?, title_source='user', attention='archived',
                  snoozed_until=NULL, deferred_at=NULL, updated_at=? WHERE thread_id=?""", (title, now, source))
    db.execute("UPDATE wake_targets SET enabled=0, watcher_pid=NULL, updated_at=? WHERE session_id=?", (now, source))
    supervision.record_retirement(db, source, now)
    from .thread_inventory import release_settled_delivery_pause
    release_settled_delivery_pause(db, source)
    store.threads.record_state_change(db, source, before, origin=("system", "role-succession", requester),
                                      reason="role_succession")


def _commit(sessions, request, fingerprint, snapshot, binding, target):
    source, store = snapshot["predecessor"], sessions.store
    with sessions._thread_lock(target):
        for thread in (source, target):
            sessions._await_persistence(thread)
            with sessions.lock:
                if thread in sessions.active:
                    raise CoordinationError("A conversation is still running.")
        url = NavigationStore(store).link(thread=target)["url"]
        with store.database_operation("roles.succession"), store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            _verify_source(db, snapshot, sessions.cwd)
            _idle(db, target)
            if _profile(db, target) != dict(snapshot["profile"], instruction_revision=binding.revision):
                raise CoordinationError("Successor settings, project or instruction binding do not match.")
            if (supervision.supervised_threads(db, target)
                    or db.execute("SELECT 1 FROM sidecar_watches WHERE target_id=? OR sidecar_id=? OR owner_id=?",
                                  (target, target, target)).fetchone()
                    or workspace_roles.held_role(db, target) or supervision.effective_supervisor(db, target)
                    or db.execute("SELECT 1 FROM work_threads WHERE thread_id=? AND turn_key IS NOT NULL",
                                  (target,)).fetchone()
                    or db.execute("SELECT 1 FROM messages WHERE recipient_session_id=?", (target,)).fetchone()
                    or db.execute("SELECT 1 FROM workspace_role_appointments WHERE to_session_id=?", (target,)).fetchone()):
                raise CoordinationError("The replacement is no longer a fresh conversation.")
            now = store.clock()
            pending = _preparation_name(fingerprint)
            title = snapshot["title"]
            retired_title = _generation_title(db, title)
            if db.execute("UPDATE browser_sessions SET name=? WHERE thread_id=? AND name=?",
                          (title, target, pending)).rowcount != 1:
                raise CoordinationError("Prepared conversation name changed.")
            db.execute("UPDATE sessions SET name=? WHERE session_id=?", (title, target))
            if db.execute("""UPDATE work_threads SET collapse_background_activity=1,
                    title=? WHERE thread_id=? AND title=?""", (title, target, pending)).rowcount != 1:
                raise CoordinationError("Prepared conversation title changed.")
            role_id, role_name = snapshot["role_id"], snapshot["role_name"]
            moved = _duties(sessions, db, source, target, role_id, now, request)
            _retire(store, db, source, retired_title, now, request.get("requester"))
            start, _ = store._insert_message(db, sender_session_id=target, recipient_session_id=target,
                body=f"You now hold the {role_name} role. Run your startup procedure before handling incoming work.",
                classification="action_required", reply_required=False,
                thread_id="event:succession:" + request["request_id"], now=now)
            receipt = {"request_id": request["request_id"], "role_id": role_id, "role_name": role_name,
                       "predecessor": source, "predecessor_title": retired_title,
                       "successor": target, "successor_title": title, "url": url,
                       "instructions": {**binding.summary(), "sha256": binding.content_digest},
                       "committed_at": now, "moved": moved,
                       "start_message_id": start["id"]}
            if db.execute("""UPDATE role_successions SET start_message_id=?,receipt=?
                    WHERE request_id=? AND successor=? AND receipt IS NULL""",
                    (start["id"], json.dumps(receipt), request["request_id"], target)).rowcount != 1:
                raise CoordinationError("Succession reservation changed.")
        sessions._publish("browser/changed", {"threadId": target})
        return receipt


def replace_holder(sessions, request):
    """Run the explicitly requested replacement on the runtime that owns the role."""
    fields = {"request_id", "role", "cwd", "reason", "instructions"}
    if (not isinstance(request, dict) or set(request) - {"requester"} != fields
            or any(not isinstance(request[key], str) or not request[key].strip() or "\0" in request[key]
                   for key in fields)
            or not re.fullmatch("[a-zA-Z0-9._-]{1,200}", request["request_id"])
            or len(request["reason"]) > 2000 or len(request["cwd"]) > 4096
            or (request.get("requester") is not None and
                (not isinstance(request["requester"], str) or len(request["requester"]) > 200))):
        raise CoordinationError("Invalid role succession request.")
    text = instruction_bindings.normalize_text(request["instructions"], verbatim=True)
    directory = str(Path(request["cwd"]).expanduser().resolve())
    if not Path(directory).is_dir() or not sessions.allows_workspace(directory):
        raise CoordinationError("Choose an existing role workspace directory.")
    # The caller can retry from a different session. The instruction text is
    # bound privately and only its digest participates in the request receipt.
    public = {**request, "instructions": instruction_bindings.content_digest(text)}
    public.pop("requester", None)
    fingerprint = hashlib.sha256(json.dumps(public, sort_keys=True).encode()).hexdigest()
    store = sessions.store

    def inspect(*, locked=False):
        with store.reading(), store._connection() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM role_successions WHERE request_id=?", (request["request_id"],)).fetchone()
            if row:
                if row["fingerprint"] != fingerprint:
                    raise CoordinationError("The request ID belongs to another succession.")
                if row["receipt"]:
                    return json.loads(row["receipt"]), None, None
                if not row["snapshot"] or (locked and (not row["successor"] or
                        not supervision.is_browser_session(db, row["successor"]))):
                    raise CoordinationError("Creation outcome uncertain. Inspect the reserved request before proceeding.")
                snapshot = json.loads(row["snapshot"])
                _verify_source(db, snapshot, sessions.cwd)
                return None, snapshot, row["successor"]
            role, problem = workspace_roles.find_role(db, request["role"], directory)
            if problem:
                raise CoordinationError(problem)
            return None, _source(db, role), None

    receipt, snapshot, _ = inspect()
    if receipt:
        return receipt
    source, profile = snapshot["predecessor"], snapshot["profile"]
    if not sessions.allows_workspace(profile["cwd"]):
        raise CoordinationError("The role holder is outside this runtime workspace.")
    with sessions.admission.enter() as allowed:
        if not allowed:
            raise CoordinationError("Runtime maintenance is pausing role succession.")
        with sessions._thread_lock(source):
            sessions._await_persistence(source)
            receipt, current, target = inspect(locked=True)
            if receipt:
                return receipt
            if current != snapshot:
                raise CoordinationError("The role appointment, conversation or settings changed during replacement.")
            with sessions.lock:
                if source in sessions.active:
                    raise CoordinationError("The predecessor is still running.")
            previous = instruction_bindings.load(store, source)
            if (previous.revision if previous else None) != profile["instruction_revision"]:
                raise CoordinationError("The original instruction binding is unavailable.")
            binding = instruction_bindings.prepare(profile["client"], profile["cwd"], system_instructions=text,
                primary_agent=previous.primary_agent if previous else None, store=store, verbatim=True)
            if previous and binding.agent_fingerprint != previous.agent_fingerprint:
                raise CoordinationError("The provider's primary agent definition changed.")
            if not target:
                target = _create(sessions, request, fingerprint, snapshot, binding)
            return _commit(sessions, request, fingerprint, snapshot, binding, target)
