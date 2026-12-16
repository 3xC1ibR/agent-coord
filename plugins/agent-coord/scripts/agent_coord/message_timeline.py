"""Read-only conversation projections of the durable coordination messages."""
import json

from .sqlite_rows import read_rows
from .store import CoordinationError
from .workspaces import matches_workspace


TIMELINE_BATCH_ROWS = 128
RECENT_MESSAGE_TAIL_LIMIT = 24
RECENT_TIMESTAMP_WINDOW_LIMIT = 48
RECENT_FULL_BODY_TAIL = 8
RECENT_BODY_PREVIEW_CHARACTERS = 512
_TIMELINE_ROWS = """SELECT m.*, sender.client AS sender_client, recipient.client AS recipient_client,
    COALESCE(st.title, sender.name, sender.session_id) AS sender_title,
    COALESCE(rt.title, recipient.name, recipient.session_id) AS recipient_title,
    sender.cwd AS sender_cwd, recipient.cwd AS recipient_cwd,
    exchange.closed_at, a.outcome AS wake_outcome,
    d.attempted_at AS delivery_attempted_at, d.submitted_at AS delivery_submitted_at,
    d.error AS delivery_error, d.evidence AS delivery_evidence,
    (SELECT r.id FROM messages r WHERE r.thread_id = m.thread_id AND r.id > m.id
        AND r.sender_session_id = m.recipient_session_id
        AND r.recipient_session_id = m.sender_session_id
        AND (r.in_reply_to = m.id OR r.in_reply_to IS NULL)
        AND r.classification != 'closure' ORDER BY r.id LIMIT 1) AS reply_id
    FROM messages m JOIN sessions sender ON sender.session_id = m.sender_session_id
    JOIN sessions recipient ON recipient.session_id = m.recipient_session_id
    LEFT JOIN work_threads st ON st.thread_id = m.sender_session_id
    LEFT JOIN work_threads rt ON rt.thread_id = m.recipient_session_id
    LEFT JOIN message_threads exchange ON exchange.thread_id = m.thread_id
    LEFT JOIN message_wake_attempts a ON a.message_id = m.id
    LEFT JOIN message_delivery_attempts d ON d.rowid =
        (SELECT rowid FROM message_delivery_attempts WHERE message_id=m.id ORDER BY attempted_at DESC, rowid DESC LIMIT 1)"""
_TIMELINE_SELECT = _TIMELINE_ROWS + " WHERE (m.sender_session_id = ? OR m.recipient_session_id = ?)"


def _timeline_rows(db, session_id):
    """Transfer finite batches without one Python/SQLite handoff per message."""
    rows, columns, after = [], None, None
    while True:
        # Page only IDs through the sender/recipient indexes. Applying LIMIT
        # after the joined projection would repeat its work for later pages.
        query = "SELECT id FROM messages WHERE (sender_session_id = ? OR recipient_session_id = ?)"
        parameters = (session_id, session_id)
        if after is not None:
            query += " AND id > ?"
            parameters += (after,)
        packed = db.execute("SELECT json_group_array(id) FROM (" + query + " ORDER BY id LIMIT ?)",
                            (*parameters, TIMELINE_BATCH_ROWS)).fetchone()[0]
        identities = json.loads(packed)
        if not identities:
            return rows
        batch = read_rows(db, _TIMELINE_ROWS + " WHERE m.id IN (SELECT value FROM json_each(?)) ORDER BY m.id",
                          (packed,), columns=columns)
        rows.extend(batch)
        if batch:
            columns = tuple(batch[0])
        if len(identities) < TIMELINE_BATCH_ROWS:
            return rows
        after = identities[-1]


def _creation_receipts(db, session_id):
    creations = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'app_control_requests'").fetchone():
        for request in db.execute(
            """SELECT request_id, sender_session_id, thread_id, result_json
               FROM app_control_requests WHERE operation = 'create' AND status = 'completed'
               AND sender_session_id = ?""",
            (session_id,),
        ):
            try:
                receipt = json.loads(request["result_json"])
            except (TypeError, ValueError):
                continue
            if isinstance(receipt, dict) and type(receipt.get("message_id")) is int:
                creations[(receipt["message_id"], request["sender_session_id"], request["thread_id"])] = request["request_id"]
    return creations


def _project_timeline_rows(rows, *, session_id, cwd, creations):
    workspace_matches: dict[str, bool] = {}
    result = []
    for row in rows:
        item = dict(row)
        outgoing = item["sender_session_id"] == session_id
        side = "recipient" if outgoing else "sender"
        item["direction"] = "sent" if outgoing else "received"
        item["creation_request_id"] = creations.get((item["id"], item["sender_session_id"], item["recipient_session_id"]))
        peer_cwd = item[side + "_cwd"]
        peer_available = workspace_matches.get(peer_cwd)
        if peer_available is None:
            peer_available = matches_workspace(peer_cwd, cwd)
            workspace_matches[peer_cwd] = peer_available
        item["counterpart"] = dict(
            session_id=item[side + "_session_id"],
            title=item[side + "_title"],
            client=item[side + "_client"],
            available=peer_available,
        )
        item["turn_id"] = item["sender_turn_id"] if outgoing else item["wake_turn_id"] or item["recipient_turn_id"]
        item["started_turn"] = not outgoing and bool(item["wake_turn_id"])
        item["reply_required"] = bool(item["reply_required"])
        item["reply_status"] = (
            "received" if item["reply_id"]
            else "closed" if item["closed_at"] is not None or item["suppressed_at"] is not None
            else "awaiting_reply"
        ) if item["reply_required"] else "not_requested"
        if item["classification"] == "closure" or item["closed_at"] is not None:
            item["status"] = "Exchange closed"
        elif item["suppressed_at"] is not None:
            item["status"] = "Superseded"
        elif item["reply_required"] and item["reply_id"]:
            item["status"] = "Reply received"
        elif item["delivered_at"] is not None:
            item["status"] = "Delivered to agent"
        elif item["delivery_submitted_at"] is not None:
            item["status"] = "Message body required"
        elif item["delivery_attempted_at"] is not None:
            item["status"] = "Delivery uncertain" if item["delivery_error"] else "Delivery unconfirmed"
        else:
            item["status"] = "Queued for agent" if item["classification"] == "action_required" else "Sent"
        for key in ("sender_cwd", "recipient_cwd"):
            item.pop(key)
        result.append(item)
    return result


def message_timeline(store, session_id, cwd=None):
    session = store.get_session(session_id)
    if not matches_workspace(session["cwd"], cwd):
        raise CoordinationError("Conversation not found in this workspace.")
    with store.reading(), store._connection() as db:
        # Reply linkage, titles, creation receipts, and every batch belong to
        # one observation, even if another connection publishes during a read.
        db.execute("BEGIN")
        creations = _creation_receipts(db, session_id)
        rows = _timeline_rows(db, session_id)
    return _project_timeline_rows(rows, session_id=session_id, cwd=cwd, creations=creations)


def message_timeline_window(
    store,
    session_id,
    cwd=None,
    *,
    visible_turn_ids=(),
    referenced_message_ids=(),
    earliest_turn_at: float | None = None,
    tail_limit: int = RECENT_MESSAGE_TAIL_LIMIT,
    include_dispatcher_handoffs: bool = False,
) -> tuple[list[dict], int, bool]:
    """Bounded coordination-message projection for ``open_conversation(recent=True)``.

    Retains the recent tail, every undelivered or awaiting-reply message, every
    open outgoing handoff, and every message anchored to a visible turn. Older
    settled card bodies are shortened to preview length so multi-megabyte
    historical message logs do not transfer on every tab switch; expanding an
    abridged card or loading complete history fetches ``/messages``.
    """
    session = store.get_session(session_id)
    if not matches_workspace(session["cwd"], cwd):
        raise CoordinationError("Conversation not found in this workspace.")
    turn_id_list = [tid for tid in dict.fromkeys(visible_turn_ids) if isinstance(tid, str) and tid]
    explicit_ids = {mid for mid in referenced_message_ids if type(mid) is int and mid > 0}
    with store.reading(), store._connection() as db:
        db.execute("BEGIN")
        creations = _creation_receipts(db, session_id)
        total_count = (
            db.execute("SELECT COUNT(*) FROM messages WHERE sender_session_id = ?", (session_id,)).fetchone()[0]
            + db.execute(
                "SELECT COUNT(*) FROM messages WHERE recipient_session_id = ? AND sender_session_id != ?",
                (session_id, session_id),
            ).fetchone()[0]
        )
        if total_count <= tail_limit:
            rows = _timeline_rows(db, session_id)
            projected = _project_timeline_rows(rows, session_id=session_id, cwd=cwd, creations=creations)
            for item in projected:
                item.pop("delivery_evidence", None)
            return projected, 0, _abridge_settled_bodies(projected)

        selected_ids: set[int] = set()
        if explicit_ids:
            packed_explicit = json.dumps(sorted(explicit_ids))
            for row in db.execute(
                """SELECT id FROM messages
                   WHERE id IN (SELECT value FROM json_each(?))
                     AND (sender_session_id = ? OR recipient_session_id = ?)""",
                (packed_explicit, session_id, session_id),
            ):
                selected_ids.add(row[0])
        for row in db.execute(
            """SELECT id FROM (
                   SELECT id FROM messages WHERE sender_session_id = ? ORDER BY id DESC LIMIT ?
               ) UNION SELECT id FROM (
                   SELECT id FROM messages WHERE recipient_session_id = ? ORDER BY id DESC LIMIT ?
               ) ORDER BY id DESC LIMIT ?""",
            (session_id, tail_limit, session_id, tail_limit, tail_limit),
        ):
            selected_ids.add(row[0])
        # Retain all undelivered, unanswered awaiting-reply, and (for dispatchers) open outgoing handoff messages.
        for row in db.execute(
            """SELECT m.id FROM messages m
               LEFT JOIN message_threads mt ON mt.thread_id = m.thread_id
               WHERE (m.sender_session_id = ? OR m.recipient_session_id = ?)
                 AND m.suppressed_at IS NULL
                 AND (
                     m.delivered_at IS NULL
                     OR (
                         m.reply_required != 0
                         AND mt.closed_at IS NULL
                         AND NOT EXISTS (
                             SELECT 1 FROM messages r
                             WHERE r.thread_id = m.thread_id
                               AND r.id > m.id
                               AND r.sender_session_id = m.recipient_session_id
                               AND r.recipient_session_id = m.sender_session_id
                               AND (r.in_reply_to = m.id OR r.in_reply_to IS NULL)
                               AND r.classification != 'closure'
                         )
                     )
                     OR (
                         ? != 0
                         AND m.sender_session_id = ?
                         AND m.classification = 'action_required'
                         AND mt.closed_at IS NULL
                     )
                 )""",
            (session_id, session_id, int(include_dispatcher_handoffs), session_id),
        ):
            selected_ids.add(row[0])
        if turn_id_list:
            packed_turns = json.dumps(turn_id_list)
            for row in db.execute(
                """SELECT id FROM messages
                   WHERE (sender_session_id = ? OR recipient_session_id = ?)
                     AND (
                         sender_turn_id IN (SELECT value FROM json_each(?))
                         OR recipient_turn_id IN (SELECT value FROM json_each(?))
                         OR wake_turn_id IN (SELECT value FROM json_each(?))
                     )""",
                (session_id, session_id, packed_turns, packed_turns, packed_turns),
            ):
                selected_ids.add(row[0])
        if earliest_turn_at is not None:
            for row in db.execute(
                """SELECT id FROM messages
                   WHERE (sender_session_id = ? OR recipient_session_id = ?)
                     AND created_at >= ?
                   ORDER BY id DESC LIMIT ?""",
                (session_id, session_id, earliest_turn_at, RECENT_TIMESTAMP_WINDOW_LIMIT),
            ):
                selected_ids.add(row[0])

        ordered_ids = sorted(selected_ids)
        rows = []
        columns = None
        for offset in range(0, len(ordered_ids), TIMELINE_BATCH_ROWS):
            packed = json.dumps(ordered_ids[offset:offset + TIMELINE_BATCH_ROWS])
            batch = read_rows(
                db,
                _TIMELINE_ROWS + " WHERE m.id IN (SELECT value FROM json_each(?)) ORDER BY m.id",
                (packed,),
                columns=columns,
            )
            rows.extend(batch)
            if batch and columns is None:
                columns = tuple(batch[0])

    projected = _project_timeline_rows(rows, session_id=session_id, cwd=cwd, creations=creations)
    for item in projected:
        item.pop("delivery_evidence", None)
    omitted_count = max(0, total_count - len(projected))
    any_abridged = _abridge_settled_bodies(projected)
    return projected, omitted_count, bool(omitted_count > 0 or any_abridged)


def _abridge_settled_bodies(projected: list[dict]) -> bool:
    """Shorten long settled bodies older than the full-body tail; return whether any was shortened.

    The saved message is lossless; ``/messages`` and the card's expansion
    fetch the complete body. Undelivered, awaiting-reply, failed-wake and
    structured event messages keep their full body.
    """
    any_abridged = False
    full_tail_cutoff = max(0, len(projected) - RECENT_FULL_BODY_TAIL)
    for index in range(full_tail_cutoff):
        item = projected[index]
        body = item.get("body")
        thread_key = item.get("thread_id") or ""
        is_unsettled = (
            item.get("delivered_at") is None
            or item.get("reply_status") == "awaiting_reply"
            or item.get("wake_outcome") == "failed"
        )
        is_structured_event = isinstance(thread_key, str) and thread_key.startswith(("event:", "app-agent-stall:"))
        if (
            isinstance(body, str)
            and len(body) > RECENT_BODY_PREVIEW_CHARACTERS
            and not is_unsettled
            and not is_structured_event
        ):
            item["body_length"] = len(body)
            item["body"] = body[:RECENT_BODY_PREVIEW_CHARACTERS]
            item["body_abridged"] = True
            any_abridged = True
    return any_abridged


def message_cursor(store):
    with store.reading(), store._connection() as db:
        return db.execute("SELECT COALESCE(MAX(seq), 0) FROM message_changes").fetchone()[0]


def message_sends(store, after=None, cwd=None):
    """Body-free live send events. Seed at the current ID on each connection."""
    with store.reading(), store._connection() as db:
        latest = db.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
        if after is None or after >= latest:
            return latest, []
        rows = db.execute("""SELECT m.id, m.sender_session_id, m.recipient_session_id,
            sender.cwd AS sender_cwd, recipient.cwd AS recipient_cwd
            FROM messages m JOIN sessions sender ON sender.session_id = m.sender_session_id
            JOIN sessions recipient ON recipient.session_id = m.recipient_session_id
            WHERE m.id > ? AND m.id <= ? ORDER BY m.id""", (after, latest)).fetchall()
    return latest, [{"method": "coordination/messageSent", "params": {
        "threadId": row["sender_session_id"], "recipientId": row["recipient_session_id"],
        "messageId": row["id"]}} for row in rows
        if matches_workspace(row["sender_cwd"], cwd) and matches_workspace(row["recipient_cwd"], cwd)]


def message_changes(store, after, cwd=None):
    with store.reading(), store._connection() as db:
        latest = db.execute("SELECT COALESCE(MAX(seq), 0) FROM message_changes").fetchone()[0]
        rows = db.execute("""SELECT DISTINCT s.session_id, s.cwd FROM sessions s
            JOIN message_changes c ON (s.session_id = c.sender_session_id OR s.session_id = c.recipient_session_id)
            WHERE c.seq > ? AND c.seq <= ?""", (after, latest)).fetchall()
    return latest, [{"method": "coordination/messages", "params": {"threadId": row["session_id"]}}
                    for row in rows if matches_workspace(row["cwd"], cwd)]
