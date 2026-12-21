"""Operator-only replacement of an app role holder.

Provider creation cannot participate in SQLite. Reserve the request before
thread/start, remember the returned ID before registration, and never repeat
an ambiguous creation. The empty thread has no authority until the appointment,
all duty changes, the first inbox message and the receipt commit together.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import uuid

from . import instruction_bindings, supervision, workspace_roles
from .navigation import NavigationStore
from .permission_modes import selected_mode
from .store import CoordinationError


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS role_successions (
        request_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, role_id TEXT NOT NULL,
        predecessor TEXT NOT NULL, successor TEXT UNIQUE, created_at REAL NOT NULL,
        start_message_id INTEGER, receipt TEXT)""")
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


# The loopback credential alone proves access to the runtime, not user presence.
# Use the OS prompt, never credentials, an agent-supplied flag or a shell command.
_AUTHENTICATION = """
ObjC.import('LocalAuthentication')
function run(argv) {
    const context = $.LAContext.alloc.init
    let result = 'waiting'
    context.evaluatePolicyLocalizedReasonReply(2, argv[0], function (success, error) {
        result = success ? 'authorized' : 'denied'
    })
    while (result === 'waiting') {
        $.NSRunLoop.currentRunLoop.runUntilDate($.NSDate.dateWithTimeIntervalSinceNow(0.1))
    }
    return result
}
"""


def _authorize(reason):
    if sys.platform != "darwin":
        raise CoordinationError("Role succession requires local macOS operator authentication.")
    try:
        response = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", _AUTHENTICATION, reason],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  timeout=90, env={"PATH": "/usr/bin:/bin"})
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CoordinationError("Could not authenticate the local operator.") from error
    if response.returncode or response.stdout.strip() != b"authorized":
        raise CoordinationError("The local operator did not authorize this role succession.")


def _profile(db, thread):
    row = db.execute("""SELECT b.client,b.cwd,b.model,b.effort,b.yolo,b.permission_mode,b.service_tier,
        b.instruction_revision,w.workspace_project_id,o.repository_id,o.project_id
        FROM browser_sessions b JOIN work_threads w USING(thread_id)
        LEFT JOIN thread_organization o USING(thread_id)
        WHERE b.thread_id=? AND b.archived=0 AND w.attention!='archived'""", (thread,)).fetchone()
    if not row or not row["model"]:
        raise CoordinationError("An open app conversation with a resolved model is required.")
    profile = dict(row)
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


def _source(db, request, workspace):
    source = request["predecessor"]
    role = workspace_roles._role(db, request["role_id"], workspace)
    appointment = db.execute("SELECT MAX(id) FROM workspace_role_appointments WHERE role_id=?",
                             (role["role_id"],)).fetchone()[0]
    if role["holder_session_id"] != source or appointment != request["appointment"]:
        raise CoordinationError("The expected role appointment changed.")
    profile = _profile(db, source)
    _idle(db, source)
    if pending_start(db, source):
        raise CoordinationError("The previous succession start is still pending.")
    completion = db.execute("SELECT MAX(id) FROM turn_completions WHERE thread_id=?", (source,)).fetchone()[0]
    turn = db.execute("SELECT turn_key FROM work_threads WHERE thread_id=?", (source,)).fetchone()[0]
    if completion != request["completion"] or turn != request["turn_key"]:
        raise CoordinationError("Conversation changed after the snapshot. Capture a fresh snapshot.")
    if profile["instruction_revision"] != request["instruction_revision"]:
        raise CoordinationError("The expected instruction binding changed.")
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
    return dict(role), profile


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


def _duties(sessions, db, source, target, role_id, now):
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
    result = workspace_roles._appoint(store, db, role_id=role_id, holder=target, requester_kind=supervision.USER,
        requester_session=None, reason="Operator requested a fresh role conversation.", workspace=None)
    if result["kept_thread_ids"] or result["deferred_thread_ids"]:
        raise CoordinationError("Supervision cannot move atomically.")
    moved["supervised_agents"] = result["moved_thread_ids"]
    return moved


def _create(sessions, request, fingerprint, role, profile):
    store = sessions.store
    source, key = request["predecessor"], request["request_id"]
    settings = {k: v for k, v in profile.items() if k not in {"instruction_revision", "yolo"}}
    if settings["workspace_project_id"] is None:
        del settings["workspace_project_id"]
    settings["name"] = _preparation_name(fingerprint)
    binding = instruction_bindings.load(store, source)
    if (binding.revision if binding else None) != profile["instruction_revision"]:
        raise CoordinationError("The original instruction binding is unavailable.")
    if binding:
        settings.update(system_instructions=binding.text, primary_agent=binding.primary_agent)

    def reserve(_record):
        with store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if _source(db, request, sessions.cwd) != (role, profile):
                raise CoordinationError("The appointment or its settings changed.")
            db.execute("""INSERT INTO role_successions(request_id,fingerprint,role_id,predecessor,created_at)
                VALUES (?,?,?,?,?)""", (key, fingerprint, role["role_id"], source, store.clock()))

    def remember(thread):
        with store._connection() as db:
            db.execute("UPDATE role_successions SET successor=? WHERE request_id=?", (thread, key))

    created = sessions.create(settings, on_validated=reserve, on_created=remember)
    return created["session"]["thread_id"]


def _preparation_name(fingerprint):
    return "Pending role appointment " + fingerprint[:16]


def _commit(sessions, request, role, profile, target):
    source, store = request["predecessor"], sessions.store
    with sessions._thread_lock(target):
        for thread in (source, target):
            sessions._await_persistence(thread)
            with sessions.lock:
                if thread in sessions.active:
                    raise CoordinationError("A conversation is still running.")
        url = NavigationStore(store).link(thread=target)["url"]
        with store.database_operation("roles.succession"), store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if _source(db, request, sessions.cwd) != (role, profile):
                raise CoordinationError("The appointment or its settings changed.")
            _idle(db, target)
            if _profile(db, target) != profile:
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
            fingerprint = db.execute("SELECT fingerprint FROM role_successions WHERE request_id=?",
                                     (request["request_id"],)).fetchone()[0]
            pending = _preparation_name(fingerprint)
            if db.execute("""UPDATE browser_sessions SET name=(SELECT name FROM browser_sessions WHERE thread_id=?)
                    WHERE thread_id=? AND name=?""", (source, target, pending)).rowcount != 1:
                raise CoordinationError("Prepared conversation name changed.")
            db.execute("UPDATE sessions SET name=(SELECT name FROM sessions WHERE session_id=?) WHERE session_id=?",
                       (source, target))
            if db.execute("""UPDATE work_threads SET collapse_background_activity=1,
                    title=(SELECT title FROM work_threads WHERE thread_id=?)
                    WHERE thread_id=? AND title=?""", (source, target, pending)).rowcount != 1:
                raise CoordinationError("Prepared conversation title changed.")
            moved = _duties(sessions, db, source, target, role["role_id"], now)
            start, _ = store._insert_message(db, sender_session_id=target, recipient_session_id=target,
                body=request["start"], classification="action_required", reply_required=False,
                thread_id="event:succession:" + request["request_id"], now=now)
            receipt = {**{k: request[k] for k in ("request_id", "role_id", "predecessor", "appointment",
                                                   "archive_digest", "instruction_revision")},
                       "successor": target, "url": url, "committed_at": now, "moved": moved,
                       "start_message_id": start["id"]}
            if db.execute("""UPDATE role_successions SET start_message_id=?,receipt=?
                    WHERE request_id=? AND successor=? AND receipt IS NULL""",
                    (start["id"], json.dumps(receipt), request["request_id"], target)).rowcount != 1:
                raise CoordinationError("Succession reservation changed.")
        sessions._publish("browser/changed", {"threadId": target})
        return receipt


def replace_holder(sessions, request):
    """Called only by the authenticated desktop control listener, never by agent requests."""
    fields = {"request_id", "role_id", "predecessor", "appointment", "completion", "turn_key",
              "instruction_revision", "start", "archive_digest"}
    if (not isinstance(request, dict) or set(request) != fields
            or not all(isinstance(request[k], str) and 0 < len(request[k]) <= 200
                       for k in ("request_id", "role_id", "predecessor", "archive_digest"))
            or not re.fullmatch("[a-f0-9]{64}", request["archive_digest"])
            or not re.fullmatch("[a-zA-Z0-9._-]+", request["request_id"])
            or type(request["appointment"]) is not int
            or not all(request[k] is None or isinstance(request[k], str) for k in ("instruction_revision", "turn_key"))
            or (request["completion"] is not None and type(request["completion"]) is not int)
            or not isinstance(request["start"], str) or not 0 < len(request["start"].strip()) <= 1000
            or len(request["start"]) > 1000 or not request["start"].isprintable()):
        raise CoordinationError("Invalid role succession request.")
    store, source = sessions.store, request["predecessor"]
    fingerprint = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()

    def inspect():
        with store.reading(), store._connection() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT * FROM role_successions WHERE request_id=?", (request["request_id"],)).fetchone()
            if row:
                if row["fingerprint"] != fingerprint:
                    raise CoordinationError("The request ID belongs to another succession.")
                if row["receipt"]:
                    return json.loads(row["receipt"]), None, None, None
                if not row["successor"] or not supervision.is_browser_session(db, row["successor"]):
                    raise CoordinationError("Creation outcome uncertain. Inspect the reserved request before proceeding.")
            role, profile = _source(db, request, sessions.cwd)
            return None, role, profile, row["successor"] if row else None

    receipt, role, profile, _ = inspect()
    if receipt:
        return receipt
    if not sessions.allows_workspace(profile["cwd"]):
        raise CoordinationError("The role holder is outside this runtime workspace.")
    _authorize("Replace one Ribbon Field role holder and transfer its schedules, messages, supervision "
               "and interactive controls. Approve only if you initiated this local command. "
               f"Appointment {request['appointment']}, request digest {fingerprint[:16]}.")
    # Never hold runtime admission while waiting for the operator. Recheck
    # the appointment after admission in case an update or another move won.
    with sessions.admission.enter() as allowed:
        if not allowed:
            raise CoordinationError("Runtime maintenance is pausing role succession.")
        with sessions._thread_lock(source):
            sessions._await_persistence(source)
            receipt, current_role, current_profile, target = inspect()
            if receipt:
                return receipt
            if (current_role, current_profile) != (role, profile):
                raise CoordinationError("The appointment or settings changed during authorization.")
            if not target:
                target = _create(sessions, request, fingerprint, role, profile)
            return _commit(sessions, request, role, profile, target)
