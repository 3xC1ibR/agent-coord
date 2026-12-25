"""Revalidate an open conversation without building it.

A client that returns to a conversation sends the entity tag of the payload it
holds. Building the payload again only to compare hashes costs as much as the
first open. This module records, per conversation and request variant, the
entity tag of the last built payload together with a *stamp*: a digest of
every durable and in-memory input the composite open reads. A later
conditional request whose stamp equals the recorded one receives ``304 Not
Modified`` without a build.

Safety rule: a 304 must guarantee byte-identical content. Two defenses apply.

1. The stamp covers every table the build reads, restricted to the rows the
   build can observe (the conversation, its family, its message
   counterparts), plus every time-dependent predicate (presence staleness,
   snooze deadlines, runtime heartbeat freshness) and every piece of in-memory
   runtime state the projection consults. ``tests/test_conversation_open.py``
   proves table coverage by tracing the build and the stamp.
2. A payload is recorded only when no write scope was admitted between the
   stamp and the end of the build, and the in-memory inputs are unchanged. The
   runtime that serves conversation opens owns its database, and every write
   scope of this process passes through the shared ``DatabaseWriter`` whose
   ``scope_sequence`` increments on admission. A change that lands during the
   build, even a toggle that reverts (pinned 1 -> 0 -> 1), therefore never
   pairs a stale body with a current stamp.

A conversation with live or lease-bound state (an active turn, a pending
provider request, an open ask, a queued close, a sidecar lease, a live stall
incident, an active review) is ineligible: its stamp is ``None`` and every
request builds the payload, exactly as before.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from collections import OrderedDict, namedtuple

from .execution_state import RUNTIME_STALE_SECONDS, _alive
from .kimi_history import PREFIX as KIMI_EXTERNAL_PREFIX
from .stall_notifications import _LIVE as LIVE_STALL_INCIDENT
from .store import CoordinationError

MEMO_LIMIT = 64
Witness = namedtuple("Witness", "digest memory sequence")
# Tables the stamp reads in full when present. They are small reference tables
# whose rows the projection joins by identifier rather than by conversation.
REFERENCE_TABLES = ("named_projects", "work_projects", "work_repositories", "workspace_projects",
                    "workspace_project_roots")
# Identifiers of every message the conversation sent or received; bound twice.
EXCHANGE_SELECTION = ("SELECT id FROM messages WHERE sender_session_id = ? "
                      "UNION SELECT id FROM messages WHERE recipient_session_id = ?")
_FOLDED_COLUMNS: dict[str, str] = {}
_COMBINED_FORMS: dict[tuple, str] = {}
_FORMS_LOCK = threading.Lock()


def _digest(parts) -> str:
    return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()


def _folded_columns(db, statement: str, parameters) -> str:
    """The expression that quotes every column of one row of ``statement`` into one text value."""
    with _FORMS_LOCK:
        columns = _FOLDED_COLUMNS.get(statement)
    if columns is None:
        description = db.execute(f"SELECT * FROM ({statement}) LIMIT 0", parameters).description
        columns = " || ',' || ".join(f'quote("{column[0]}")' for column in description)
        with _FORMS_LOCK:
            _FOLDED_COLUMNS[statement] = columns
    return columns


def _combined(db, parts: list[tuple[str, tuple]]) -> tuple:
    """Every statement of ``parts`` reduced to one text value, all read in one statement.

    Each statement becomes one column: its row count and its rows, quoted
    cell by cell and concatenated in the statement's own order, so a change
    to any cell changes the value while Python receives one row for the
    whole stamp instead of one result per table.
    """
    key = tuple(statement for statement, _ in parts)
    with _FORMS_LOCK:
        form = _COMBINED_FORMS.get(key)
    if form is None:
        selections = []
        for statement, parameters in parts:
            columns = _folded_columns(db, statement, parameters)
            selections.append(f"(SELECT COUNT(*) || CHAR(31) || COALESCE(GROUP_CONCAT({columns}, CHAR(30)), '')"
                              f" FROM ({statement}))")
        form = "SELECT " + ", ".join(selections)
        with _FORMS_LOCK:
            _COMBINED_FORMS[key] = form
    bound = tuple(value for _, parameters in parts for value in parameters)
    return tuple(db.execute(form, bound).fetchone())


class ConversationOpenValidator:
    """Entity-tag memory for ``GET /api/browser/conversations/<id>/open?view=recent``."""

    def __init__(self, sessions):
        self.sessions = sessions
        self.memo: OrderedDict[tuple, tuple[str, str, int]] = OrderedDict()
        self.lock = threading.Lock()
        self.short_circuits = 0
        self.recorded = 0
        self.ineligible = 0

    # ----- memo -------------------------------------------------------------
    def lookup(self, thread_id: str, variant: tuple) -> tuple[str, str, int] | None:
        with self.lock:
            entry = self.memo.get((thread_id, variant))
            if entry is not None:
                self.memo.move_to_end((thread_id, variant))
            return entry

    def remember(self, thread_id: str, variant: tuple, stamp: str, tag: str, length: int) -> None:
        with self.lock:
            self.memo[(thread_id, variant)] = (stamp, tag, length)
            self.memo.move_to_end((thread_id, variant))
            while len(self.memo) > MEMO_LIMIT:
                self.memo.popitem(last=False)
            self.recorded += 1

    def forget(self, thread_id: str | None = None) -> None:
        with self.lock:
            if thread_id is None:
                self.memo.clear()
            else:
                for key in [key for key in self.memo if key[0] == thread_id]:
                    del self.memo[key]

    def matches(self, thread_id: str, variant: tuple, stamp: str | None) -> tuple[str, int] | None:
        """The recorded ``(tag, length)`` when ``stamp`` is current for this variant."""
        if stamp is None:
            return None
        entry = self.lookup(thread_id, variant)
        if entry is None or entry[0] != stamp:
            return None
        with self.lock:
            self.short_circuits += 1
        return entry[1], entry[2]

    # ----- stamp ------------------------------------------------------------
    def stamp(self, thread_id: str) -> str | None:
        """Digest of every input of a recent open of ``thread_id``; ``None`` when ineligible."""
        witness = self.witness(thread_id)
        return witness.digest if witness is not None else None

    def witness(self, thread_id: str) -> Witness | None:
        """The stamp with what ``unchanged`` needs to prove a build observed exactly its state."""
        sessions = self.sessions
        store = sessions.store
        if thread_id.startswith(KIMI_EXTERNAL_PREFIX):
            return self._ineligible()
        writer = store._writer
        with writer.condition:
            sequence = writer.scope_sequence if writer.active_scope_id is None else None
        if sequence is None:
            # A write in progress may land after this read; nothing built now can be recorded.
            return self._ineligible()
        family = sessions.family_snapshot()
        component = family.component(thread_id)
        if thread_id not in component:
            component = [thread_id, *component]
        memory = self._memory_parts(thread_id, component)
        if memory is None:
            return self._ineligible()
        with store.reading(), store._connection() as db:
            durable = self._durable_parts(db, thread_id, component)
        if durable is None:
            return self._ineligible()
        memory_digest = _digest(memory)
        return Witness(_digest((family.stamp, memory_digest, durable)), memory_digest, sequence)

    def unchanged(self, witness: Witness, thread_id: str) -> bool:
        """Whether no write scope was admitted and no in-memory input changed since ``witness``."""
        writer = self.sessions.store._writer
        with writer.condition:
            if writer.scope_sequence != witness.sequence or writer.active_scope_id is not None:
                return False
        family = self.sessions.family_snapshot()
        component = family.component(thread_id)
        if thread_id not in component:
            component = [thread_id, *component]
        memory = self._memory_parts(thread_id, component)
        return memory is not None and _digest(memory) == witness.memory

    def _ineligible(self):
        with self.lock:
            self.ineligible += 1
        return None

    def _memory_parts(self, thread_id: str, component: list[str]):
        sessions = self.sessions
        members = set(component)
        with sessions.lock:
            if thread_id in sessions.active:
                return None
            waiting = sorted((key, request["params"].get("threadId")) for key, request in sessions.requests.items()
                             if request["params"].get("threadId") in members)
            if any(target == thread_id for _, target in waiting):
                return None
            resident = sessions.histories.get(thread_id)
            resident_mark = None
            if resident is not None:
                turns = resident.get("turns") or []
                if any(turn.get("status") == "inProgress" for turn in turns):
                    return None
                resident_mark = (id(resident), len(turns),
                                 tuple((turn.get("id"), turn.get("status"), len(turn.get("items") or ()),
                                        turn.get("completedAt")) for turn in turns),
                                 tuple(sorted((key, repr(value)) for key, value in resident.items() if key != "turns")))
            active = sorted(members & set(sessions.active))
            loaded = sorted(members & set(sessions.loaded))
            revision = sessions.turn_revisions.get(thread_id, 0)
            watchdog = getattr(sessions, "watchdog", None)
            if watchdog:
                def _stamped_health(member: str):
                    snapshot = watchdog.snapshot(member)
                    if snapshot is None or member == thread_id:
                        return snapshot
                    return {key: value for key, value in snapshot.items() if key != "quiet_seconds"}

                health = tuple((member, repr(_stamped_health(member))) for member in sorted(members))
            else:
                health = ()
            client_catalogs = tuple(sorted((client, _digest(catalog)) for client, catalog in sessions.model_catalogs.items()))
            permission_catalogs = tuple(sorted((repr(key), _digest(value))
                                               for key, value in sessions.permission_catalogs.items()))
        execution = getattr(sessions, "execution", None)
        if execution is not None:
            if execution.turn_waits.get(thread_id):
                return None
            turn_waits = tuple(sorted((member, repr(execution.turn_waits.get(member))) for member in members
                                      if execution.turn_waits.get(member)))
        else:
            turn_waits = ()
        projection = getattr(sessions, "projection", None)
        observation = getattr(projection, "unloaded_observation", None)
        unloaded = None
        if observation is not None:
            unloaded = (thread_id in observation["excluded"], observation["revisions"].get(thread_id, 0),
                        bool(getattr(projection.in_event, "active", False)))
        steering = bool(sessions.antigravity.steering_supported(thread_id)) if hasattr(sessions, "antigravity") else None
        kimi = getattr(sessions, "kimi", None)
        kimi_marks = (bool(getattr(kimi, "steering_supported", lambda _: False)(thread_id)),
                      bool(getattr(kimi, "supports_fork", lambda _: False)(thread_id)))
        return (sessions.cwd, tuple(sorted(getattr(sessions, "extra_workspaces", ()) or ())), waiting, resident_mark, active, loaded, revision, health, client_catalogs,
                permission_catalogs, turn_waits, unloaded, steering, kimi_marks,
                sorted(sessions.usage_recovery_attempts) if thread_id in getattr(sessions, "usage_recovery_attempts", ()) else None)

    def _durable_parts(self, db, thread_id: str, component: list[str]):
        store = self.sessions.store
        now = store.clock()
        stale_after = store.stale_after_seconds
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        present = tables.__contains__
        hasher = hashlib.sha256()
        members = json.dumps(sorted(set(component)))

        def rows(statement, parameters=()):
            return [tuple(row) for row in db.execute(statement, parameters)]

        def record(value):
            hasher.update(repr(value).encode("utf-8"))
            hasher.update(b"\x1f")

        parts: list[tuple[str, tuple]] = []

        def add(statement, parameters=()):
            # Collected and read as the columns of one combined statement at the end.
            parts.append((statement, tuple(parameters)))

        record(db.execute("PRAGMA schema_version").fetchone()[0])

        identity = db.execute(
            """SELECT s.turn_active, s.cwd, t.project_cwd FROM sessions s
               JOIN work_threads t ON t.thread_id = s.session_id WHERE s.session_id = ?""", (thread_id,)).fetchone()
        if identity is None or identity["turn_active"]:
            return None
        if not self.sessions.allows_thread(thread_id, cwd=identity["cwd"], project_cwd=identity["project_cwd"]):
            return None
        # Live or lease-bound state makes the conversation ineligible; one
        # statement answers every exclusion.
        exclusions: list[tuple[str, tuple]] = []
        if present("native_subagents"):
            exclusions.append(("SELECT 1 FROM native_subagents WHERE thread_id = ?", (thread_id,)))
        if present("asks"):
            exclusions.append(("SELECT 1 FROM asks WHERE session_id = ? AND status = 'open'", (thread_id,)))
        if present("thread_close_requests"):
            exclusions.append(("SELECT 1 FROM thread_close_requests WHERE thread_id = ? AND status IN ('queued', 'closing')",
                               (thread_id,)))
        if present("sidecar_watches"):
            exclusions.append(("SELECT 1 FROM sidecar_watches WHERE target_id = ? OR sidecar_id = ?",
                               (thread_id, thread_id)))
        if present("app_control_requests"):
            exclusions.append(("""SELECT 1 FROM app_control_requests WHERE operation = 'sidecar'
                                  AND status NOT IN ('completed', 'cancelled')
                                  AND json_extract(payload_json, '$.target_id') = ?""", (thread_id,)))
        if present("app_agent_stall_incidents"):
            exclusions.append((f"""SELECT 1 FROM app_agent_stall_incidents i JOIN work_threads t ON t.thread_id = i.thread_id
                                   WHERE i.thread_id IN (SELECT value FROM json_each(?)) AND i.alert_count > 0
                                   AND {LIVE_STALL_INCIDENT}""", (members,)))
        if present("review_runs"):
            exclusions.append(("""SELECT 1 FROM review_runs WHERE state NOT IN ('complete', 'failed', 'cancelled')
                                  AND (owner_id IN (SELECT value FROM json_each(?))
                                       OR critic_id IN (SELECT value FROM json_each(?)))""", (members, members)))
        if exclusions and any(db.execute(
                "SELECT " + ", ".join(f"EXISTS ({statement})" for statement, _ in exclusions),
                tuple(value for _, parameters in exclusions for value in parameters)).fetchone()):
            return None

        # The conversation's exchanges name their counterparts; their names,
        # clients and workspaces appear in the message timeline. The exchange
        # set is expressed as a subquery so no statement carries its identifiers.
        exchange = EXCHANGE_SELECTION
        exchange_parameters = (thread_id, thread_id)
        scope_ids = set(component)
        related = ["SELECT sender_session_id FROM messages WHERE recipient_session_id = ?",
                   "SELECT recipient_session_id FROM messages WHERE sender_session_id = ?",
                   """SELECT forked_from_thread_id FROM work_threads
                      WHERE thread_id IN (SELECT value FROM json_each(?)) AND forked_from_thread_id IS NOT NULL"""]
        related_parameters = [thread_id, thread_id, members]
        if present("dispatch_requests"):
            related.append("SELECT target_id FROM dispatch_requests WHERE dispatcher_id = ?")
            related_parameters.append(thread_id)
        for row in db.execute(" UNION ".join(related), tuple(related_parameters)):
            scope_ids.add(row[0])
        scope_ids.discard(None)
        scope = json.dumps(sorted(scope_ids))

        # Sessions: every column but the heartbeat, plus the presence predicate it decides.
        add("""SELECT session_id, client, cwd, name, activity, bead_id, write_scope_json, started_at, ended_at,
                      turn_active, lease_mode, scope_requested_at, last_tool_json, last_context_revision,
                      last_context_json, (ended_at IS NULL AND last_seen_at >= ?) AS fresh
               FROM sessions WHERE session_id IN (SELECT value FROM json_each(?)) ORDER BY session_id""",
            (now - stale_after, scope))
        add("""SELECT t.*, (t.snoozed_until IS NOT NULL AND t.snoozed_until <= ?) AS snooze_elapsed
               FROM work_threads t WHERE t.thread_id IN (SELECT value FROM json_each(?)) ORDER BY t.thread_id""",
            (now, scope))
        # The availability predicate of notification owners, restricted to the family.
        add("""SELECT t.thread_id FROM work_threads t JOIN sessions s ON s.session_id = t.thread_id
               WHERE t.thread_id IN (SELECT value FROM json_each(?))
                 AND (s.ended_at IS NULL AND s.last_seen_at >= ?) ORDER BY t.thread_id""",
            (members, now - stale_after))
        add("SELECT * FROM browser_sessions WHERE thread_id IN (SELECT value FROM json_each(?)) ORDER BY thread_id",
            (members,))
        add("""SELECT thread_id, COUNT(*), MAX(id), MAX(refreshed_at), MAX(created_at)
               FROM thread_checkpoints WHERE thread_id IN (SELECT value FROM json_each(?)) GROUP BY thread_id""",
            (members,))
        add("SELECT * FROM thread_checkpoints WHERE thread_id = ? ORDER BY id DESC LIMIT 1", (thread_id,))
        add("""SELECT thread_id, COUNT(*), MAX(id), TOTAL(id), TOTAL(length(label)), TOTAL(length(target))
               FROM thread_links WHERE thread_id IN (SELECT value FROM json_each(?)) GROUP BY thread_id""", (members,))
        add("SELECT * FROM thread_links WHERE thread_id = ? ORDER BY id", (thread_id,))
        add("""SELECT thread_id, COUNT(*), MAX(id), TOTAL(id), TOTAL(id * id), TOTAL(length(status)),
                      SUM(status = 'completed'), COUNT(completed_at), TOTAL(completed_at), TOTAL(id * completed_at),
                      COUNT(notified_at), TOTAL(notified_at), TOTAL(id * notified_at)
               FROM turn_completions WHERE thread_id IN (SELECT value FROM json_each(?))
               GROUP BY thread_id ORDER BY thread_id""", (members,))
        add("""SELECT * FROM turn_completions WHERE thread_id = ? ORDER BY id DESC LIMIT 8""", (thread_id,))
        if present("response_classification_cache"):
            add("""SELECT COUNT(*), TOTAL(r.rowid), TOTAL(r.rowid * r.rowid), MAX(r.updated_at), TOTAL(r.updated_at),
                          TOTAL(r.rowid * r.updated_at), TOTAL(r.attempts), TOTAL(r.rowid * r.attempts),
                          TOTAL(length(r.status)), TOTAL(length(r.choice)), TOTAL(r.confidence),
                          TOTAL(length(r.probabilities_json)), TOTAL(length(r.error)), COUNT(r.lease_token),
                          TOTAL(r.retry_at), TOTAL(r.lease_until)
                   FROM response_classification_cache r
                   WHERE r.completion_id IN (SELECT id FROM turn_completions
                                             WHERE thread_id IN (SELECT value FROM json_each(?)))""", (members,))
        if present("turn_notification_context"):
            add("""SELECT thread_id, COUNT(*), TOTAL(rowid), TOTAL(rowid * rowid), TOTAL(length(origin)),
                          TOTAL(length(owner_thread_id)), TOTAL(length(turn_key)),
                          COUNT(checkpoint_id), TOTAL(checkpoint_id), TOTAL(rowid * checkpoint_id),
                          TOTAL(silent_requested), TOTAL(rowid * silent_requested),
                          TOTAL(silent_completed), TOTAL(rowid * silent_completed),
                          TOTAL(prior_completion_id), TOTAL(rowid * prior_completion_id),
                          TOTAL(prior_checkpoint_id), TOTAL(rowid * prior_checkpoint_id),
                          TOTAL(prior_checkpoint_current), TOTAL(rowid * prior_checkpoint_current)
                   FROM turn_notification_context WHERE thread_id IN (SELECT value FROM json_each(?))
                   GROUP BY thread_id ORDER BY thread_id""", (members,))
        if present("browser_inbox_wake"):
            add("SELECT * FROM browser_inbox_wake WHERE thread_id IN (SELECT value FROM json_each(?)) ORDER BY thread_id",
                (members,))
        if present("browser_turn_health"):
            add("SELECT * FROM browser_turn_health WHERE thread_id IN (SELECT value FROM json_each(?)) ORDER BY thread_id",
                (members,))
        if present("execution_snapshots"):
            add("""SELECT * FROM execution_snapshots WHERE thread_id IN (SELECT value FROM json_each(?))
                   ORDER BY thread_id, runtime_id""", (members,))
            runtimes = rows("""SELECT runtime_id, pid, closed_at, (heartbeat_at IS NOT NULL AND ? - heartbeat_at BETWEEN 0 AND ?)
                               FROM execution_runtimes WHERE runtime_id IN (
                                   SELECT runtime_id FROM execution_snapshots
                                   WHERE thread_id IN (SELECT value FROM json_each(?))) ORDER BY runtime_id""",
                           (now, RUNTIME_STALE_SECONDS, members))
            record([(*row, _alive(row[1]) if row[1] else None) for row in runtimes])
        if present("turn_wait_accounting"):
            add("SELECT * FROM turn_wait_accounting WHERE thread_id IN (SELECT value FROM json_each(?)) ORDER BY thread_id",
                (members,))
        if present("turn_stop_requests"):
            add("""SELECT * FROM turn_stop_requests WHERE thread_id IN (SELECT value FROM json_each(?))
                   ORDER BY thread_id, turn_id""", (members,))
        if present("asks"):
            add("""SELECT session_id, COUNT(*), MAX(id), MAX(updated_at), SUM(status = 'open'), SUM(blocking)
                   FROM asks WHERE session_id IN (SELECT value FROM json_each(?)) GROUP BY session_id""", (members,))
        # Message state, for the inbox predicates of every family member and the timeline of this conversation.
        add("""SELECT t.thread_id,
                      (SELECT json_object('count', COUNT(*), 'oldest', MIN(created_at)) FROM messages
                       WHERE recipient_session_id = t.thread_id AND classification = 'action_required'
                         AND delivered_at IS NULL AND suppressed_at IS NULL),
                      EXISTS (SELECT 1 FROM messages WHERE recipient_session_id = t.thread_id AND wake_turn_id = t.turn_id),
                      (SELECT COUNT(*) FROM messages WHERE recipient_session_id = t.thread_id AND delivered_at IS NULL)
               FROM work_threads t WHERE t.thread_id IN (SELECT value FROM json_each(?)) ORDER BY t.thread_id""",
            (members,))
        # Message rows change after creation only in their delivery, wake,
        # turn and classification columns, which are folded exactly; identity
        # sums cover insertions and deletions. One scan of the exchanged rows
        # serves both the message fold and the message-thread aggregate.
        thread_aggregate = ""
        if present("message_threads"):
            thread_aggregate = """,
                       (SELECT COUNT(*) || ':' || TOTAL(mt.created_at) || ':' || TOTAL(mt.updated_at) || ':'
                               || COALESCE(MAX(mt.updated_at), '') || ':' || TOTAL(mt.updated_at * mt.updated_at) || ':'
                               || COUNT(mt.closed_at) || ':' || TOTAL(mt.closed_at)
                        FROM message_threads mt WHERE mt.thread_id IN (SELECT thread_id FROM exchanged)) AS threads"""
        add(f"""WITH exchanged AS MATERIALIZED (
                    SELECT id, thread_id, delivered_at, acknowledged_at, suppressed_at, wake_turn_id, sender_turn_id,
                           recipient_turn_id, classification
                    FROM messages WHERE sender_session_id = ? OR recipient_session_id = ?)
                SELECT (SELECT COUNT(*) || ':' || COALESCE(MAX(id), '') || ':' || TOTAL(id) || ':' || TOTAL(id * id) || ':'
                               || COALESCE(GROUP_CONCAT(id || ':' || COALESCE(delivered_at, '') || ':'
                                                        || COALESCE(acknowledged_at, '') || ':'
                                                        || COALESCE(suppressed_at, '') || ':' || COALESCE(wake_turn_id, '') || ':'
                                                        || COALESCE(sender_turn_id, '') || ':' || COALESCE(recipient_turn_id, '') || ':'
                                                        || COALESCE(classification, ''), ';'), '')
                        FROM exchanged) AS exchanged_messages{thread_aggregate}""", exchange_parameters)
        add(f"""SELECT COUNT(*), MAX(id), TOTAL(id), TOTAL(id * id) FROM messages
                WHERE in_reply_to IN ({exchange})""", exchange_parameters)
        if present("message_wake_attempts"):
            add(f"""SELECT COUNT(*), TOTAL(rowid), TOTAL(rowid * rowid), TOTAL(attempted_at), MAX(attempted_at),
                           TOTAL(length(outcome)), TOTAL(length(detail)), TOTAL(length(session_id)),
                           SUM(outcome = 'sent'), SUM(outcome = 'failed'), SUM(outcome = 'claimed')
                    FROM message_wake_attempts WHERE message_id IN ({exchange})""", exchange_parameters)
        if present("message_delivery_attempts"):
            add(f"""SELECT message_id, turn_id, attempted_at, submitted_at, error, channel, provider_turn_id, boundary_id,
                           length(evidence), length(full_body)
                    FROM message_delivery_attempts WHERE message_id IN ({exchange})
                    ORDER BY message_id, attempted_at""", exchange_parameters)
        if present("message_body_reads"):
            add(f"""SELECT * FROM message_body_reads WHERE message_id IN ({exchange}) ORDER BY rowid""",
                exchange_parameters)
        if present("app_control_requests"):
            add("""SELECT request_id, operation, status, thread_id, updated_at, created_at, error
                   FROM app_control_requests WHERE sender_session_id = ? ORDER BY request_id""", (thread_id,))
        if present("thread_close_requests"):
            add("""SELECT * FROM thread_close_requests WHERE thread_id IN (SELECT value FROM json_each(?))
                   ORDER BY thread_id, created_at, rowid""", (members,))
        if present("dispatch_settings"):
            add("SELECT * FROM dispatch_settings WHERE thread_id IN (SELECT value FROM json_each(?)) ORDER BY thread_id",
                (members,))
        if present("dispatch_requests"):
            add("SELECT * FROM dispatch_requests WHERE dispatcher_id = ? OR target_id = ? ORDER BY id", (thread_id, thread_id))
        if present("browser_message_queue"):
            add("""SELECT id, thread_id, state, error, owner, created_at, window_id, dispatch_id, dispatch_reviewed,
                          length(message), length(images_json), length(mentions_json)
                   FROM browser_message_queue WHERE thread_id = ?
                      OR dispatch_id IN (SELECT id FROM dispatch_requests WHERE dispatcher_id = ?) ORDER BY id""",
                (thread_id, thread_id))
        if present("browser_submission_receipts"):
            add("""SELECT thread_id, request_id, payload_hash, state, updated_at, created_at, error, length(result_json)
                   FROM browser_submission_receipts WHERE thread_id = ? ORDER BY request_id""", (thread_id,))
        if present("review_runs"):
            add("""SELECT id, owner_id, critic_id, request_id, cwd, standard, state, phase, draft_hash, error, created_at,
                          deadline, finished_at, completion_id, length(request_json), length(packet_json), length(draft)
                   FROM review_runs WHERE owner_id IN (SELECT value FROM json_each(?))
                      OR critic_id IN (SELECT value FROM json_each(?)) ORDER BY id""", (members, members))
            add("""SELECT run_id, stage, actor_id, message_id, turn_id, draft_hash, completed_at, length(result_json)
                   FROM review_steps WHERE run_id IN (
                       SELECT id FROM review_runs WHERE owner_id IN (SELECT value FROM json_each(?))
                          OR critic_id IN (SELECT value FROM json_each(?))) ORDER BY run_id, stage""",
                (members, members))
        for table in ("thread_usage_samples", "thread_usage_baselines", "thread_usage_context", "thread_usage_notes",
                      "thread_usage_epochs"):
            if present(table):
                add(f"SELECT COUNT(*), MAX(rowid), TOTAL(rowid) FROM {table} WHERE thread_id = ?", (thread_id,))
                if table != "thread_usage_samples":
                    add(f"SELECT * FROM {table} WHERE thread_id = ? ORDER BY rowid", (thread_id,))
        if present("thread_organization"):
            add("SELECT * FROM thread_organization WHERE thread_id IN (SELECT value FROM json_each(?)) ORDER BY thread_id",
                (scope,))
        for table in REFERENCE_TABLES:
            if present(table):
                add(f"SELECT * FROM {table} ORDER BY rowid")
        if present("transcript_heads"):
            add("SELECT * FROM transcript_heads WHERE thread_id = ?", (thread_id,))
        if present("thread_turns"):
            add("""SELECT COUNT(*), MAX(turn_seq), MAX(file_generation), TOTAL(compact_length), TOTAL(full_length),
                          MAX(completed_at), SUM(status = 'completed'), MAX(started_at)
                   FROM thread_turns WHERE thread_id = ?""", (thread_id,))
            add("SELECT * FROM thread_turns WHERE thread_id = ? ORDER BY turn_seq DESC LIMIT 32", (thread_id,))
        if present("app_agent_stall_incidents"):
            add("""SELECT * FROM app_agent_stall_incidents WHERE thread_id IN (SELECT value FROM json_each(?))
                   ORDER BY id""", (members,))
        if present("native_subagents"):
            add("""SELECT * FROM native_subagents WHERE parent_thread_id IN (SELECT value FROM json_each(?))
                      OR thread_id IN (SELECT value FROM json_each(?)) ORDER BY thread_id""", (members, members))
        if present("delegations"):
            add("""SELECT * FROM delegations WHERE parent_session_id IN (SELECT value FROM json_each(?))
                      OR child_session_id IN (SELECT value FROM json_each(?)) ORDER BY delegation_id""",
                (members, members))
        for table in ("antigravity_sessions", "kimi_sessions", "muse_sessions", "claude_sessions"):
            if present(table):
                add(f"SELECT * FROM {table} WHERE thread_id = ?", (thread_id,))
        if present("thread_instruction_bindings"):
            add("SELECT * FROM thread_instruction_bindings WHERE thread_id = ? ORDER BY rowid", (thread_id,))
        record(_combined(db, parts))
        record(self.sessions.schedules._database_stamp(db))
        return hasher.hexdigest()
