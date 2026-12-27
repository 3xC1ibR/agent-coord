"""User attention is separate from agent message delivery and turn subscriptions."""
from __future__ import annotations

import json

from .organization import app_agent_creators


# Turns no person started. ``external_work`` is an assignment from an outside
# system such as a Stoic task reminder or scheduled job.
AUTOMATIC_ORIGINS = {"schedule", "coordination", "dispatch", "compaction", "external_work"}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS notification_preferences (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        distinguish_standing INTEGER NOT NULL CHECK (distinguish_standing IN (0, 1))
    )""")
    # A side table keeps older running hooks compatible with the new runtime.
    db.execute("""CREATE TABLE IF NOT EXISTS turn_notification_context (
        thread_id TEXT NOT NULL, turn_key TEXT NOT NULL,
        origin TEXT NOT NULL, owner_thread_id TEXT,
        checkpoint_id INTEGER,
        PRIMARY KEY (thread_id, turn_key)
    )""")
    columns = {row["name"] for row in db.execute("PRAGMA table_info(turn_notification_context)")}
    for field in ("silent_requested", "silent_completed", "prior_completion_id",
                  "prior_checkpoint_id", "prior_checkpoint_current"):
        if field not in columns:
            db.execute(f"ALTER TABLE turn_notification_context ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0")


def preferences(store):
    with store.reading(), store._connection() as db:
        row = db.execute("SELECT distinguish_standing FROM notification_preferences WHERE id = 1").fetchone()
    return {"distinguish_standing": row is None or bool(row[0])}


def configure_preferences(store, body):
    from .store import CoordinationError
    if set(body) != {"distinguish_standing"} or type(body["distinguish_standing"]) is not bool:
        raise CoordinationError("Choose whether to distinguish role and pinned notifications.")
    with store.database_operation("notifications.configure", priority="foreground"), store._connection() as db:
        db.execute("""INSERT INTO notification_preferences (id, distinguish_standing) VALUES (1, ?)
            ON CONFLICT (id) DO UPDATE SET distinguish_standing=excluded.distinguish_standing""",
            (body["distinguish_standing"],))
    return body


def standing_source(thread):
    if thread.get("role"):
        return {"kind": "role", "name": thread["role"]["name"]}
    if thread.get("pinned") and not (thread.get("supervisor_thread_id") or thread.get("parent")
                                     or thread.get("forked_from") and not thread.get("supervised_by_user")):
        return {"kind": "pinned"}
    return None


def label_standing(store, events):
    """Attach presentation metadata only to workspace-scoped notification records."""
    thread_ids = {event["thread_id"] for event in events if event.get("thread_id")}
    if not thread_ids:
        return events
    from . import supervision
    with store.reading(), store._connection() as db:
        related = supervision.relations(db)
        rows = db.execute("""SELECT t.thread_id, t.pinned, t.forked_from_thread_id,
            EXISTS(SELECT 1 FROM delegations d WHERE d.child_session_id=t.thread_id) AS delegated
            FROM json_each(?) ids JOIN work_threads t ON t.thread_id=ids.value
            WHERE t.pinned""", (json.dumps(sorted(thread_ids)),)).fetchall()
        sources = {}
        for row in rows:
            tid = row["thread_id"]
            creator = app_agent_creators(db, tid).get(tid) if tid not in related["overrides"] else None
            sources[tid] = standing_source({"pinned": True, "parent": row["delegated"],
                "forked_from": row["forked_from_thread_id"], **supervision.display_fields(tid, creator, related)})
        for event in events:
            tid = event.get("thread_id")
            role = related["roles"].get(tid)
            source = standing_source({"role": role}) if role else sources.get(tid)
            if source:
                event["notification_source"] = source
    return events


def preserve_response(db, thread, turn_key):
    """Keep the receipt source of an automatic wake. Consecutive silent turns share one source."""
    thread_id = thread["thread_id"]
    previous = db.execute("""SELECT prior_completion_id, prior_checkpoint_id, prior_checkpoint_current
        FROM turn_notification_context WHERE thread_id=? AND turn_key=? AND silent_completed=1""",
        (thread_id, thread["turn_key"])).fetchone()
    if previous is None:
        completion = db.execute("SELECT id FROM turn_completions WHERE thread_id=? AND turn_key=?",
                                (thread_id, thread["turn_key"])).fetchone()
        checkpoint = db.execute("SELECT id, refreshed_at FROM thread_checkpoints WHERE thread_id=? ORDER BY id DESC LIMIT 1",
                                (thread_id,)).fetchone()
        current = bool(checkpoint and (completion or not thread["turn_key"])
                       and checkpoint["refreshed_at"] >= (thread["turn_started_at"] or 0))
        previous = (completion["id"] if completion else 0, checkpoint["id"] if checkpoint else 0, current)
    db.execute("""UPDATE turn_notification_context SET prior_completion_id=?, prior_checkpoint_id=?,
                  prior_checkpoint_current=? WHERE thread_id=? AND turn_key=?""", (*previous, thread_id, turn_key))


def prior_responses(db, contexts):
    """Batch the original response records for silent turns, independently of newer read receipts."""
    contexts = list(contexts)
    if not contexts:
        return {}
    completions = {r["id"]: dict(r) for r in db.execute("""SELECT c.id, c.status, c.completed_at,
        n.origin, n.owner_thread_id, n.silent_requested FROM turn_completions c LEFT JOIN turn_notification_context n
        ON n.thread_id=c.thread_id AND n.turn_key=c.turn_key WHERE c.id IN (SELECT value FROM json_each(?))""",
        (json.dumps([c["prior_completion_id"] for c in contexts]),))}
    checkpoints = {r["id"]: dict(r) for r in db.execute("""SELECT id, next_actor, next_action, created_at, phase
        FROM thread_checkpoints WHERE id IN (SELECT value FROM json_each(?))""",
        (json.dumps([c["prior_checkpoint_id"] for c in contexts]),))}
    result = {}
    for context in contexts:
        completion = completions.get(context["prior_completion_id"])
        result[context["thread_id"]] = {
            "turn_completion": {k: completion[k] for k in ("id", "status", "completed_at")} if completion else None,
            "checkpoint": checkpoints.get(context["prior_checkpoint_id"]),
            "checkpoint_stale": not context["prior_checkpoint_current"],
            "notification_context": {k: completion[k] for k in ("origin", "owner_thread_id", "silent_requested")} if completion else None,
        }
    return result


def uses_prior_receipts(context, completion):
    return context and (context["silent_completed"] or not completion and context["origin"] in AUTOMATIC_ORIGINS)


def annotate_turn_origins(*, db_reader, thread_id, thread):
    """Return the thread with each shown turn no person started marked by
    ``turnOrigin``, and each turn its agent completed silently by ``silentCompletion``.

    The conversation view folds those turns on request. Only the turns in the
    payload are read, so the cost follows the history window, not the thread.
    Turns are copied: the payload can share objects with resident history.
    """
    turns = (thread or {}).get("turns")
    keys = [turn["id"] for turn in turns or () if isinstance(turn, dict) and isinstance(turn.get("id"), str)]
    if not keys:
        return thread
    # One bounded statement; ThreadStore creates the table when the store opens.
    with db_reader.reading(), db_reader._connection() as db:
        rows = {row["turn_key"]: (row["origin"], row["silent_completed"]) for row in db.execute(
            """SELECT turn_key, origin, silent_completed FROM turn_notification_context
               WHERE thread_id=? AND turn_key IN (SELECT value FROM json_each(?))""",
            (thread_id, json.dumps(keys)))}
    annotated = []
    for turn in turns:
        origin, silent = rows.get(turn.get("id") if isinstance(turn, dict) else None, (None, 0))
        marks = {}
        if origin in AUTOMATIC_ORIGINS:
            marks["turnOrigin"] = origin
        if silent:
            marks["silentCompletion"] = True
        annotated.append({**turn, **marks} if marks else turn)
    return {**thread, "turns": annotated}


def record_context(db, thread_id, turn_id, context):
    db.execute("""INSERT INTO turn_notification_context (thread_id, turn_key, origin, owner_thread_id, silent_requested)
        VALUES (?, ?, ?, ?, ?) ON CONFLICT(thread_id, turn_key) DO UPDATE SET
        origin = CASE WHEN origin = 'user' THEN origin ELSE excluded.origin END,
        silent_requested = CASE WHEN origin = 'user' OR excluded.origin = 'user' THEN 0
                                ELSE MAX(silent_requested, excluded.silent_requested) END,
        owner_thread_id = CASE WHEN origin = 'user' THEN owner_thread_id ELSE excluded.owner_thread_id END""",
        (thread_id, turn_id, context["origin"], context.get("owner_thread_id"), context.get("silent_requested", False)))


def record_and_snapshot_context(db, thread_id, turn_id, context):
    db.execute(
        """INSERT INTO turn_notification_context (thread_id, turn_key, origin, owner_thread_id, silent_requested, checkpoint_id)
        VALUES (?, ?, ?, ?, ?, (
            SELECT cp.id FROM thread_checkpoints cp JOIN turn_completions c ON c.thread_id = cp.thread_id
            WHERE cp.thread_id = ? AND cp.turn_id IS ? AND c.turn_key = ? AND cp.created_at <= c.completed_at
            ORDER BY cp.id DESC LIMIT 1
        ))
        ON CONFLICT(thread_id, turn_key) DO UPDATE SET
            origin = CASE WHEN turn_notification_context.origin = 'user' THEN turn_notification_context.origin ELSE excluded.origin END,
            owner_thread_id = CASE WHEN turn_notification_context.origin = 'user' THEN turn_notification_context.owner_thread_id ELSE excluded.owner_thread_id END,
            silent_requested = CASE WHEN turn_notification_context.origin = 'user' OR excluded.origin = 'user' THEN 0
                                    ELSE MAX(turn_notification_context.silent_requested, excluded.silent_requested) END,
            silent_completed = CASE WHEN excluded.origin = 'user' THEN 0 ELSE silent_completed END,
            checkpoint_id = COALESCE(turn_notification_context.checkpoint_id, excluded.checkpoint_id)""",
        (thread_id, turn_id, context["origin"], context.get("owner_thread_id"), context.get("silent_requested", False),
         thread_id, turn_id, turn_id),
    )


def snapshot_checkpoint(db, thread_id, turn_id):
    db.execute("""UPDATE turn_notification_context SET checkpoint_id = (
        SELECT cp.id FROM thread_checkpoints cp JOIN turn_completions c ON c.thread_id = cp.thread_id
        WHERE cp.thread_id = ? AND cp.turn_id IS ? AND c.turn_key = ? AND cp.created_at <= c.completed_at
        ORDER BY cp.id DESC LIMIT 1) WHERE thread_id = ? AND turn_key = ? AND checkpoint_id IS NULL""",
        (thread_id, turn_id, turn_id, thread_id, turn_id))


def root_owner(thread_id, creators):
    current, seen = thread_id, set()
    while current not in seen:
        seen.add(current)
        creator = creators.get(current)
        if not creator or creator["mode"] != "orchestration":
            return current
        current = creator["thread_id"]
    return thread_id  # Malformed historical cycles must not hide a request.


def automatic_context(store, thread_id):
    with store._connection() as db:
        creators = app_agent_creators(db)
        owner = root_owner(thread_id, creators)
        messages = db.execute("""SELECT m.* FROM messages m JOIN message_wake_attempts a
            ON a.message_id = m.id WHERE a.session_id = ? AND a.outcome = 'claimed'
            AND m.delivered_at IS NULL ORDER BY m.id""", (thread_id,)).fetchall()
        creator = creators.get(thread_id)
        # Dispatch creates an independently user-facing conversation. A reply
        # contract or a reply from a peer is coordination, not dispatch.
        if creator and creator["mode"] is None and messages and all(
                m["sender_session_id"] == creator["thread_id"] and not m["reply_required"]
                and m["in_reply_to"] is None and not m["thread_id"].startswith("event:")
                for m in messages):
            return {"origin": "dispatch", "owner_thread_id": thread_id}
        # Reusing a specialist need not change its permanent creation record.
        if owner == thread_id:
            for message in messages:
                sender = message["sender_session_id"]
                checkpoint = db.execute("SELECT phase FROM thread_checkpoints WHERE thread_id = ? ORDER BY id DESC LIMIT 1",
                                        (sender,)).fetchone()
                if message["reply_required"] and checkpoint and checkpoint["phase"] == "orchestrating":
                    owner = root_owner(sender, creators)
                    break
        is_owner = any(c["mode"] == "orchestration" and root_owner(child, creators) == thread_id
                       for child, c in creators.items())
        is_owner = is_owner or db.execute("SELECT 1 FROM turn_notification_context WHERE owner_thread_id = ? AND thread_id != ? LIMIT 1",
                                         (thread_id, thread_id)).fetchone() is not None
        return {"origin": "coordination", "owner_thread_id": owner if owner != thread_id or is_owner else None}


def available_owners(db, store, *, candidates=None):
    # Filter in SQLite and return one row. Python's sqlite3 releases and
    # reacquires the GIL for every result row, which convoys behind other
    # request threads when thousands of rows are filtered here.
    restriction, parameters = "", ()
    if candidates is not None:
        ids = [identity for identity in candidates if identity]
        if not ids:
            return set()
        restriction = "AND t.thread_id IN (SELECT value FROM json_each(?))"
        parameters = (json.dumps(ids),)
    tables = {row[0] for row in db.execute("""SELECT name FROM sqlite_master WHERE type = 'table'
        AND name IN ('browser_inbox_wake', 'browser_sessions')""")}
    paused = ("NOT EXISTS (SELECT 1 FROM browser_inbox_wake w WHERE w.thread_id = t.thread_id AND w.paused = 1)"
              if "browser_inbox_wake" in tables else "1")
    browser = ("EXISTS (SELECT 1 FROM browser_sessions b WHERE b.thread_id = t.thread_id)"
               if "browser_sessions" in tables else "0")
    owners = db.execute(f"""SELECT json_group_array(t.thread_id) FROM work_threads t
        JOIN sessions s ON s.session_id = t.thread_id
        LEFT JOIN turn_completions c ON c.thread_id = t.thread_id AND c.turn_key = t.turn_key
        WHERE t.attention IS NOT 'archived' {restriction} AND {paused}
        AND (s.turn_active OR c.status IS NULL OR c.status NOT IN ('failed', 'interrupted'))
        AND ({browser} OR s.ended_at IS NULL AND s.last_seen_at >= ?)""",
        (*parameters, store.clock() - store.stale_after_seconds)).fetchone()[0]
    return set(json.loads(owners))


def decide(thread, *, waiting=False, owners=(), provider_input=None):
    """Return a presentation policy; never acknowledge messages or completions.

    `waiting` is any live need for the user (provider input, a blocking ask or
    a paused inbox); `provider_input` is the provider request alone and
    defaults to `waiting`.
    """
    incident = thread.get("stall_incident")
    if incident and incident.get("last_user_alert_at") is not None:
        return {"quiet": False, "notify": True, "owner_thread_id": thread["thread_id"], "needs_user": True}
    context = thread.get("notification_context") or {}
    if context.get("silent_requested"):
        completion = thread.get("turn_completion") or {}
        checkpoint = thread.get("checkpoint") if not thread.get("checkpoint_stale") else None
        if (waiting or completion.get("status") == "completed" and not context.get("silent_completed")
                or completion.get("status") == "failed" or (thread.get("turn_health") or {}).get("state") == "stalled"
                or checkpoint and checkpoint["next_actor"] == "user"):
            return {"quiet": False, "notify": True, "owner_thread_id": thread["thread_id"], "needs_user": True}
    origin = context.get("origin")
    owner = context.get("owner_thread_id")
    legacy_child = origin is None and thread.get("automatic_turn") and thread.get("creation_mode") == "orchestration"
    if legacy_child:
        owner = thread.get("created_by_thread_id")
    internal = origin == "coordination" or legacy_child
    supervised = thread.get("supervisor_thread_id") not in (None, thread["thread_id"])
    if supervised and internal:
        # An app agent's automatic work reaches the user only when it fails,
        # stalls or needs provider input: the rule of WorkingSet.escalates in
        # the web interface. Its questions, checkpoint requests and results go
        # to its supervisor, and an escalation is its own item, never rolled
        # into the parent. A turn the user started directly stays user-facing.
        completion = thread.get("turn_completion")
        stalled = thread.get("status") == "stalled" or (thread.get("turn_health") or {}).get("state") == "stalled"
        surfaces = bool(waiting if provider_input is None else provider_input) or stalled or bool(
            completion and completion["status"] == "failed")
        return {"quiet": not surfaces, "notify": surfaces, "owner_thread_id": thread["thread_id"],
                "needs_user": surfaces}
    checkpoint = thread.get("checkpoint") if not thread.get("checkpoint_stale") else None
    completion = thread.get("turn_completion")
    needs_user = bool(waiting or checkpoint and checkpoint["next_actor"] == "user" and checkpoint["next_action"])
    waiting_for_agents = bool(checkpoint and checkpoint["phase"] == "orchestrating"
                             and checkpoint["next_actor"] in {"agent", "external"})
    delivered = bool(owner == thread["thread_id"] and checkpoint
                     and checkpoint["phase"] != "orchestrating" and checkpoint["next_actor"] == "nobody")
    failed = bool(completion and completion["status"] == "failed")
    # A stopped/closed/failed owner cannot be relied on to recover a child.
    stranded = failed and (not owner or owner == thread["thread_id"] or owner not in owners)
    # A thread the user made quiet (or external work submitted as quiet)
    # reports only a failure or a request that needs the user. Stalls that
    # alerted the user returned above; approvals and asks set needs_user.
    muted = bool(thread.get("quiet")) and not failed
    quiet = not needs_user and ((internal and not delivered and not stranded)
                                or waiting_for_agents and not failed or muted)
    return {"quiet": quiet, "notify": not quiet,
            "owner_thread_id": owner if internal and owner in owners else thread["thread_id"],
            "needs_user": needs_user}


def group_attention(threads):
    """Roll up live child needs without changing receipts or saved placement."""
    by_id = {thread["thread_id"]: thread for thread in threads}
    groups = {}
    for thread in threads:
        owner = by_id.get(thread.get("attention_owner_thread_id"))
        if (not thread["needs_attention"] or not owner or owner is thread
                or owner["attention"] == "archived" or owner["snoozed"]
                or owner["attention"] != thread["attention"]):
            continue
        groups.setdefault(owner["thread_id"], []).append(thread)
    for owner_id, children in groups.items():
        owner = by_id[owner_id]
        items = ([owner] if owner["needs_attention"] else []) + children
        owner["attention_items"] = [{"thread_id": item["thread_id"], "title": item["title"],
            "key": item["attention_key"], "reason": item["attention_reason"],
            "action": item.get("attention_action") or "Needs your input"} for item in items]
        owner["needs_attention"] = True
        owner["attention_reason"] = "blocked" if any(i["attention_reason"] == "blocked" for i in items) else "review"
        owner["attention_key"] = "group:" + "|".join(sorted(str(i["attention_key"]) for i in items))
        owner["attention_since"] = min(i["attention_since"] for i in items if i["attention_since"] is not None)
        owner["attention_target_thread_id"] = items[0]["thread_id"]
        owner["can_handle_response"] = False  # Each underlying need has its own receipt.
        for child in children:
            # Retain the underlying need for filters/search and direct reads.
            # Presentation folds it only while its owner is actually visible.
            child["attention_grouped_under"] = owner_id
    return threads
