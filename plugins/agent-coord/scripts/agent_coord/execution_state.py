"""Sanitized execution evidence for metadata reads; never load a provider.

An active turn is a lifecycle fact, not proof that a model or tool is working.
Only the owning runtime's live request map establishes a native approval wait.

Turn wait accounting records, per thread and exact turn, the union of intervals
during which at least one native user request (approval, question or
elicitation) was pending. The interface subtracts it from the turn's elapsed
time so the Working timer reports active time only. The runtime computes it in
transition order under the provider event lock and persists absolute values, so
a coalesced or retried write can never lose or double-count an interval.
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime

from .store import _iso

RUNTIME_STALE_SECONDS = 180
APPROVAL_METHODS = frozenset({
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
    "item/permissions/requestApproval",
})
ANSWER_METHODS = frozenset({"item/tool/requestUserInput", "mcpServer/elicitation/request"})
TERMINAL_STATES = frozenset({"idle", "failed", "stopped", "interrupted"})


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS execution_runtimes (
        runtime_id TEXT PRIMARY KEY, pid INTEGER NOT NULL,
        heartbeat_at REAL NOT NULL, closed_at REAL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS execution_snapshots (
        thread_id TEXT PRIMARY KEY REFERENCES sessions(session_id),
        runtime_id TEXT NOT NULL, turn_id TEXT, state TEXT NOT NULL,
        source TEXT NOT NULL, observed_at REAL NOT NULL,
        pending_json TEXT NOT NULL, permissions_json TEXT NOT NULL)""")
    # A separate table keeps execution_snapshots' positional insert valid for
    # an older runtime after rollback; older runtimes ignore this table.
    db.execute("""CREATE TABLE IF NOT EXISTS turn_wait_accounting (
        thread_id TEXT PRIMARY KEY REFERENCES sessions(session_id),
        turn_id TEXT NOT NULL, wait_seconds REAL NOT NULL DEFAULT 0,
        waiting_since REAL, updated_at REAL NOT NULL)""")


TURN_WAIT_UPSERT = """INSERT INTO turn_wait_accounting
    SELECT ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM sessions WHERE session_id=?)
    ON CONFLICT(thread_id) DO UPDATE SET turn_id=excluded.turn_id,
    wait_seconds=excluded.wait_seconds, waiting_since=excluded.waiting_since,
    updated_at=excluded.updated_at
    WHERE turn_wait_accounting.updated_at <= excluded.updated_at"""


def _epoch(value):
    try:
        return datetime.fromisoformat(value).timestamp() if isinstance(value, str) else None
    except ValueError:
        return None


def turn_wait_fields(turn_id, wait_seconds, waiting_since):
    return {"turn_wait_turn_id": turn_id, "turn_wait_seconds": float(wait_seconds or 0.0),
            "turn_waiting_since": waiting_since}


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, ValueError, OverflowError):
        return False


# Both the inventory and individual reads join the exact current turn.
EXECUTION_FIELDS = """s.session_id, s.turn_active, t.turn_id AS current_turn_id,
        c.status AS completion_status, c.completed_at, stop.requested_at AS stop_at,
        x.runtime_id, x.turn_id, x.state, x.source, x.observed_at, x.pending_json, x.permissions_json,
        r.pid, r.heartbeat_at, r.closed_at, a.id AS ask_id, a.created_at AS ask_created_at,
        w.wait_seconds AS turn_wait_seconds, w.waiting_since AS turn_waiting_since"""

EXECUTION_JOINS = """
        LEFT JOIN turn_completions c ON c.thread_id = t.thread_id AND c.turn_key = t.turn_key
        LEFT JOIN turn_stop_requests stop ON stop.thread_id = t.thread_id AND stop.turn_id = t.turn_id
        LEFT JOIN execution_snapshots x ON x.thread_id = s.session_id
        LEFT JOIN execution_runtimes r ON r.runtime_id = x.runtime_id
        LEFT JOIN turn_wait_accounting w ON w.thread_id = s.session_id AND w.turn_id = t.turn_id
        LEFT JOIN asks a ON a.id = (SELECT id FROM asks WHERE session_id = s.session_id
            AND status = 'open' AND blocking = 1 ORDER BY id LIMIT 1)"""


def read_many(store, db, thread_ids):
    """One indexed batch for session and thread lists, including durable asks."""
    rows = db.execute(f"""SELECT {EXECUTION_FIELDS}
        FROM json_each(?) ids JOIN sessions s ON s.session_id = ids.value
        LEFT JOIN work_threads t ON t.thread_id = s.session_id
        {EXECUTION_JOINS}""", (json.dumps(list(thread_ids)),)).fetchall()
    return project_executions(store, rows)


def project_executions(store, rows):
    """Snapshot age is not wait age. Runtime heartbeat and process liveness bound freshness."""
    now, processes, result = store.clock(), {}, {}
    for row in rows:
        value = {"state": "unknown", "source": "unavailable", "freshness": "unknown",
                 "observed_at": None, "turn_id": row["current_turn_id"],
                 "runtime_id": row["runtime_id"], "runtime_heartbeat_at": _iso(row["heartbeat_at"]),
                 "stale_after_seconds": RUNTIME_STALE_SECONDS, "pending_requests": [],
                 **turn_wait_fields(row["current_turn_id"] if row["turn_wait_seconds"] is not None else None,
                                     row["turn_wait_seconds"], row["turn_waiting_since"])}
        value["permissions"] = json.loads(row["permissions_json"]) if row["permissions_json"] else None
        matching = row["state"] is not None and row["turn_id"] == row["current_turn_id"]
        if matching:
            pid = row["pid"]
            if pid not in processes:
                processes[pid] = bool(pid and _alive(pid))
            live = (processes[pid] and row["closed_at"] is None
                    and row["heartbeat_at"] is not None
                    and 0 <= now - row["heartbeat_at"] <= RUNTIME_STALE_SECONDS)
            recorded = row["state"] in TERMINAL_STATES
            value.update(source=row["source"], observed_at=_iso(row["observed_at"]), turn_id=row["turn_id"],
                         freshness="live" if live else "recorded" if recorded else "stale")
            if live or recorded:
                value["state"] = row["state"]
            if live:
                value["pending_requests"] = json.loads(row["pending_json"])
        # Exact-turn durable completion/Stop evidence also works after restart,
        # and takes precedence over an older pending snapshot.
        completed = row["completion_status"]
        if completed and (not matching or not row["turn_active"] or row["completed_at"] >= row["observed_at"]):
            state = ("stopped" if row["stop_at"] is not None and completed != "completed" else
                     "idle" if completed == "completed" else
                     "failed" if completed == "failed" else "interrupted")
            value.update(state=state, source="user_stop" if state == "stopped" else "turn_completion",
                         freshness="recorded", observed_at=_iso(row["completed_at"]),
                         turn_id=row["current_turn_id"], runtime_id=None, runtime_heartbeat_at=None, pending_requests=[])
        # A durable blocking ask remains open independently of native execution.
        # Do not override a deliberate Stop or a native approval still pending.
        if row["ask_id"] and value["state"] not in {"stopped", "failed", "waiting_approval", "interrupted"}:
            value.update(state="waiting_answer", source="blocking_ask", freshness="recorded",
                         ask_id=row["ask_id"], observed_at=_iso(row["ask_created_at"]), runtime_id=None,
                         runtime_heartbeat_at=None)
        result[row["session_id"]] = value
    return result


def permission_settings(db, record, execution):
    """Separate the saved selection, pending mutations, and native observation."""
    from .permission_modes import selected_mode
    result = {"selected_mode": selected_mode(record), "saved_yolo": bool(record.get("yolo")),
              "last_native_observation": execution.get("permissions"),
              "execution_freshness": execution["freshness"], "pending_changes": []}
    for row in db.execute("""SELECT * FROM app_control_requests
        WHERE thread_id = ? AND operation = 'settings' AND status IN ('queued', 'running')
        ORDER BY created_at, request_id""", (record["thread_id"],)):
        payload = json.loads(row["payload_json"])
        requested = {k: payload[k] for k in ("yolo", "permission_mode") if k in payload}
        if requested:
            result["pending_changes"].append({"request_id": row["request_id"],
                "status": row["status"], "requested_at": _iso(row["created_at"]), **requested})
    return result


class RuntimeExecution:
    """Transition-only bookkeeping from BrowserSessions' authoritative map."""

    def __init__(self, sessions):
        self.sessions = sessions
        self.store = sessions.store
        self.runtime_id = str(uuid.uuid4())
        self.permissions = {}
        # thread_id -> {"turn_id", "wait_seconds", "waiting_since"}; guarded by
        # sessions.lock and captured with the coordinator projection.
        self.turn_waits = {}
        self._projection = threading.local()
        with self.store._connection() as db:
            initialize(db)
            self.started_at = self.store.clock()
            db.execute("INSERT INTO execution_runtimes VALUES (?, ?, ?, NULL)",
                       (self.runtime_id, os.getpid(), self.started_at))
        # A projection restore replaces this with the state captured atomically
        # with the request map; this read covers restarts without one.
        seeded = []
        with self.store.reading(), self.store._connection() as db:
            recorded = {row["thread_id"]: dict(row) for row in db.execute("""SELECT w.* FROM turn_wait_accounting w
                JOIN work_threads t ON t.thread_id = w.thread_id AND t.turn_id = w.turn_id""")}
            self.turn_waits = {thread_id: {"turn_id": row["turn_id"], "wait_seconds": float(row["wait_seconds"]),
                                           "waiting_since": row["waiting_since"]} for thread_id, row in recorded.items()}
            # Reconcile with a newer exact-turn snapshot, which a runtime that
            # predates this accounting (for example after rollback) still writes.
            # A snapshot keeps only the latest observation, so transitions that
            # older runtime made within one turn are approximated by its last
            # snapshot; the next turn starts exact.
            # A snapshot without pending requests closes an open interval at
            # its observation. One with pending requests opens a wait known
            # only to it at the earliest recorded receipt, never before a
            # closure already recorded for the same turn.
            for row in db.execute("""SELECT x.thread_id, x.turn_id, x.pending_json, x.observed_at
                    FROM execution_snapshots x
                    JOIN work_threads t ON t.thread_id = x.thread_id AND t.turn_id = x.turn_id"""):
                wait = self.turn_waits.get(row["thread_id"])
                same = bool(wait and wait["turn_id"] == row["turn_id"])
                pending = json.loads(row["pending_json"] or "[]")
                newer = same and row["observed_at"] > recorded[row["thread_id"]]["updated_at"]
                if not pending:
                    if newer and wait["waiting_since"] is not None:
                        self.turn_waits[row["thread_id"]] = {**wait, "waiting_since": None, "wait_seconds":
                            wait["wait_seconds"] + max(0.0, row["observed_at"] - wait["waiting_since"])}
                        seeded.append(row["thread_id"])
                    continue
                if same and wait["waiting_since"] is not None:
                    continue
                received = [_epoch(p.get("received_at")) for p in pending if isinstance(p, dict)]
                received = [value for value in received if value is not None]
                if not received:
                    continue
                since = min(received)
                if same:
                    since = max(since, recorded[row["thread_id"]]["updated_at"])
                base = wait if same else {"turn_id": row["turn_id"], "wait_seconds": 0.0}
                self.turn_waits[row["thread_id"]] = {**base, "waiting_since": since}
                seeded.append(row["thread_id"])
        if seeded:
            observed = self.store.clock()
            with self.store._connection() as db:
                for thread_id in seeded:
                    wait = self.turn_waits[thread_id]
                    db.execute(TURN_WAIT_UPSERT, (thread_id, wait["turn_id"], wait["wait_seconds"],
                                                  wait["waiting_since"], observed, thread_id))

    def heartbeat(self):
        with self.store._connection() as db:
            db.execute("UPDATE execution_runtimes SET heartbeat_at = ? WHERE runtime_id = ? AND closed_at IS NULL",
                       (self.store.clock(), self.runtime_id))
        self.open_restored_waits()
        self.settle_turn_waits()

    def open_restored_waits(self, thread_id=None):
        """Open the wait for requests restored without a capture.

        Projection restore and adapter reattachment place requests directly in
        the map. Without this, answering such a request would close nothing.
        The interval opens at the earliest retained receipt time; the next
        capture persists it. A wait already open keeps its original start.
        """
        sessions = self.sessions
        with sessions.lock:
            earliest = {}
            for request in sessions.requests.values():
                params = request.get("params") or {}
                identity = params.get("threadId")
                turn_id = sessions.active.get(identity)
                if (not turn_id or thread_id is not None and identity != thread_id
                        or params.get("turnId") and params["turnId"] != turn_id):
                    continue
                received = request.get("received_at")
                received = received if isinstance(received, (int, float)) else self.store.clock()
                earliest[identity] = min(earliest.get(identity, received), received)
            for identity, received in earliest.items():
                wait = self.turn_waits.get(identity)
                turn_id = sessions.active[identity]
                if wait and wait["turn_id"] == turn_id and wait["waiting_since"] is not None:
                    continue
                base = wait if wait and wait["turn_id"] == turn_id else {"turn_id": turn_id, "wait_seconds": 0.0}
                self.turn_waits[identity] = {**base, "waiting_since": min(received, self.store.clock())}
                # One ordered write path: the capture chain publishes and saves it.
                self.capture(identity, record_wait=True)

    def settle_turn_waits(self):
        """Close a recorded wait whose live turn no longer has a pending request.

        Every request removal path captures, so this only repairs a wait
        restored from durable state whose request did not survive a restart.
        Only a turn this runtime owns has an authoritative request map.
        """
        sessions = self.sessions
        with sessions.lock:
            waiting = {request.get("params", {}).get("threadId") for request in sessions.requests.values()}
            stale = [thread_id for thread_id, wait in self.turn_waits.items()
                     if wait["waiting_since"] is not None and thread_id not in waiting
                     and sessions.active.get(thread_id) == wait["turn_id"]]
        for thread_id in stale:
            self.capture(thread_id, source="turn_wait_settlement")

    @contextmanager
    def track_wait_changes(self, changes: set[str]):
        """Record only the projecting callback's changes, including multi-turn disconnects."""
        previous = getattr(self._projection, "wait_changes", None)
        self._projection.wait_changes = changes
        try:
            yield
        finally:
            self._projection.wait_changes = previous

    def _account_turn_wait(self, thread_id, turn_id, requests, now):
        """Advance the union wait interval for one exact turn; return (wait, changed).

        Overlapping requests form one interval. The interval opens at the
        earliest pending request's receipt and closes when none remain.
        """
        if not turn_id:
            return None, False
        previous = self.turn_waits.get(thread_id)
        if previous and previous["turn_id"] != turn_id and self.sessions.active.get(thread_id) != turn_id:
            # A late observation for another turn (for example a delayed
            # settings capture) never replaces the active turn's record.
            return previous, False
        wait = (dict(previous) if previous and previous["turn_id"] == turn_id else
                {"turn_id": turn_id, "wait_seconds": 0.0, "waiting_since": None})
        if requests and wait["waiting_since"] is None:
            received = [r.get("received_at") for r in requests if isinstance(r.get("received_at"), (int, float))]
            wait["waiting_since"] = min([now, *received])
        elif not requests and wait["waiting_since"] is not None:
            wait["wait_seconds"] += max(0.0, now - wait["waiting_since"])
            wait["waiting_since"] = None
        self.turn_waits[thread_id] = wait
        return wait, wait != previous

    def observe_permissions(self, thread_id, record):
        """Called on native settings observation or accepted sticky override."""
        # Settings and turn admission run outside provider event projection.
        # Publish both views together under the lock used by capture and state().
        with self.sessions.lock:
            effective = record.get("permission_mode_effective")
            observation = {
                "selected_mode": record.get("permission_mode"), "saved_yolo": bool(record.get("yolo")),
                "effective_mode": effective,
                "recorded_at": _iso(self.store.clock()), "runtime_id": self.runtime_id}
            if record.get("client") == "codex":
                self.sessions.permission_effective[thread_id] = effective
            self.permissions[thread_id] = observation

    def _pending_requests(self, thread_id, turn_id):
        pending, waiting_requests = [], []
        for key, request in self.sessions.requests.items():
            params, method = request.get("params") or {}, request.get("method", "")
            if params.get("threadId") != thread_id:
                continue
            if turn_id and params.get("turnId") and params["turnId"] != turn_id:
                continue
            kind = ("approval" if method in APPROVAL_METHODS else
                    "answer" if method in ANSWER_METHODS else "unsupported")
            # Whitelist only transport metadata. Tool arguments, commands,
            # answers, elicitation schemas and credentials stay private.
            pending.append({"request_key": key, "method": method, "kind": kind,
                            "received_at": _iso(request.get("received_at"))})
            waiting_requests.append(request)
        return pending, waiting_requests

    @staticmethod
    def _request_state(pending):
        return ("waiting_approval" if any(p["kind"] == "approval" for p in pending) else
                "waiting_answer" if any(p["kind"] == "answer" for p in pending) else "unknown")

    def transfer_retained(self, source_pid, retained):
        """Move only the owner of unchanged evidence for verified, active turns.

        The frozen source has drained its writes and the candidate has not
        opened admission. Never synthesize an observation, refresh a permission
        or open/settle a wait here. An ordinary capture supersedes this evidence.
        """
        if not _alive(source_pid):
            return
        sessions = self.sessions
        rows = []
        with sessions.lock:
            for tid, (turn_id, provider) in retained.items():
                if sessions.active.get(tid) != turn_id:
                    continue
                pending, requests = self._pending_requests(tid, turn_id)
                if any(r["params"].get("turnId") != turn_id for r in requests):
                    continue
                if provider == "claude" and any(
                        sessions.claude.requests.get(r.get("id"), (None,))[0] != tid for r in requests):
                    continue
                state = self._request_state(pending) if pending else "running"
                if state == "unknown":
                    continue
                wait = self.turn_waits.get(tid)
                if (not wait or wait["turn_id"] != turn_id
                        or bool(pending) != (wait["waiting_since"] is not None)):
                    continue
                rows.append((tid, turn_id, provider, state, json.dumps(pending), json.dumps(self.permissions.get(tid)),
                             wait["waiting_since"], wait["wait_seconds"]))
        if not rows:
            return
        with self.store.database_operation("execution_state.transfer"), self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            now = self.store.clock()
            # Fail closed on an ambiguous PID, a closed source or expired heartbeat.
            owners = db.execute("""SELECT source.runtime_id FROM execution_runtimes source
                JOIN execution_runtimes candidate ON candidate.runtime_id=? AND candidate.pid=?
                WHERE source.pid=? AND source.runtime_id<>candidate.runtime_id
                    AND source.closed_at IS NULL AND candidate.closed_at IS NULL
                    AND source.heartbeat_at BETWEEN ? AND ? AND candidate.heartbeat_at BETWEEN ? AND ?
                LIMIT 2""", (self.runtime_id, os.getpid(), source_pid, now - RUNTIME_STALE_SECONDS, now,
                             now - RUNTIME_STALE_SECONDS, now)).fetchall()
            if len(owners) != 1:
                return
            source_id = owners[0][0]
            db.executemany("""UPDATE execution_snapshots AS x SET runtime_id=?
                WHERE x.runtime_id=? AND x.observed_at < ? AND x.thread_id=? AND x.turn_id=?
                AND EXISTS (SELECT 1 FROM sessions s JOIN work_threads t ON t.thread_id=s.session_id
                    WHERE s.session_id=x.thread_id AND s.client=? AND s.turn_active=1 AND s.ended_at IS NULL
                    AND t.turn_id=x.turn_id AND t.turn_key=x.turn_id
                    AND NOT EXISTS (SELECT 1 FROM turn_completions c
                        WHERE c.thread_id=t.thread_id AND c.turn_key=t.turn_key)
                    AND NOT EXISTS (SELECT 1 FROM turn_stop_requests stop
                        WHERE stop.thread_id=t.thread_id AND stop.turn_id=t.turn_id))
                AND x.state=? AND x.pending_json=? AND x.permissions_json=?
                AND EXISTS (SELECT 1 FROM turn_wait_accounting w WHERE w.thread_id=x.thread_id
                    AND w.turn_id=x.turn_id AND w.waiting_since IS ? AND w.wait_seconds=?)""",
                ((self.runtime_id, source_id, self.started_at, *row) for row in rows))

    def capture(self, thread_id, *, state=None, source="provider_event", turn_id=None, accepted_input=False,
                record_wait=False, wait_ended_at=None):
        if not thread_id:
            return
        sessions = self.sessions
        # Caller holds the same reentrant lock used by request receipt/removal.
        with sessions.lock:
            turn_id = turn_id or sessions.active.get(thread_id)
            pending, waiting_requests = self._pending_requests(thread_id, turn_id)
            if pending:
                state = self._request_state(pending)
                source = "provider_request"
            state = state or ("running" if thread_id in sessions.active else "idle")
            observed = self.store.clock()
            permissions = self.permissions.get(thread_id)
            payload = (thread_id, self.runtime_id, turn_id, state, source, observed, json.dumps(pending), json.dumps(permissions))
            # A retained receipt can prove an answer long after submission.
            # Keep the observation current without charging downtime to the user.
            wait_time = (min(observed, wait_ended_at) if wait_ended_at is not None and not waiting_requests
                         else observed)
            wait, wait_changed = self._account_turn_wait(thread_id, turn_id, waiting_requests, wait_time)
            wait_changed = wait_changed or (record_wait and wait is not None)
            changes = getattr(self._projection, "wait_changes", None)
            if wait_changed and changes is not None:
                changes.add(thread_id)
            if wait_changed and hasattr(sessions, "_publish"):
                sessions._publish("turn/wait/updated", {"threadId": thread_id, "turnId": wait["turn_id"],
                                  "turnWaitSeconds": wait["wait_seconds"], "turnWaitingSince": wait["waiting_since"]})
            # A capture without a turn still carries the latest accounting, so
            # replacing an earlier coalesced write never drops a transition.
            wait = self.turn_waits.get(thread_id)
            wait_payload = wait and (thread_id, wait["turn_id"], wait["wait_seconds"], wait["waiting_since"], observed)

            def persist():
                with self.store.database_operation("execution_state.persist", priority="background"), self.store._connection() as db:
                    # Optional status bookkeeping must not hold the provider event
                    # lock for the store's normal five-second writer timeout.
                    # BrowserPersistence retries contention in transition order.
                    db.execute("PRAGMA busy_timeout = 0")
                    # Ignore late retries from a previous runtime after a new owner
                    # has supplied newer evidence. BrowserPersistence orders this
                    # runtime's own writes without replaying provider operations.
                    # Native provider children need not have an app session. Test
                    # registration atomically with the optional snapshot write;
                    # never create a session or fail a foreign-key constraint for
                    # an event that belongs to the provider's own conversation.
                    db.execute("""INSERT INTO execution_snapshots
                        SELECT ?, ?, ?, ?, ?, ?, ?, ?
                        WHERE EXISTS (SELECT 1 FROM sessions WHERE session_id=?)
                        ON CONFLICT(thread_id) DO UPDATE SET runtime_id=excluded.runtime_id,
                        turn_id=excluded.turn_id, state=excluded.state, source=excluded.source,
                        observed_at=excluded.observed_at, pending_json=excluded.pending_json,
                        permissions_json=excluded.permissions_json
                        WHERE execution_snapshots.observed_at <= excluded.observed_at""", (*payload, thread_id))
                    # Absolute values: a coalesced later write carries the whole state.
                    if wait_payload:
                        db.execute(TURN_WAIT_UPSERT, (*wait_payload, thread_id))
            # Accepted input already owns a native receipt. Its supplemental running/idle
            # snapshot can drain in order after a follow-up. Pending requests and
            # every independently received provider transition retain the input barrier.
            # Submit under the lock so queue order equals transition order: a
            # coalesced replacement then always carries the newest state. A
            # wait transition is required so a clean shutdown drains it.
            sessions.persistence.submit(persist, key=thread_id, coalesce="execution", required=wait_changed,
                                        blocks_input=not (accepted_input and not pending and state in {"running", "idle"}))

    def close(self):
        with self.store._connection() as db:
            db.execute("UPDATE execution_runtimes SET closed_at = ? WHERE runtime_id = ?",
                       (self.store.clock(), self.runtime_id))
