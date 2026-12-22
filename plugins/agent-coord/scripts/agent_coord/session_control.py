"""Owner-routed interactive control and a durable journal of public output.

Local callers identify themselves through their registered coordination session.
A caller needs current supervision (creator provenance by default) or an
explicit local --adopt grant.
Never export reasoning, tool output, or partial agent-message deltas.
"""
from __future__ import annotations

import hashlib
import json
import time

from . import supervision
from .message_delivery import AGENT_MESSAGE_LABEL
from .store import CoordinationError

# A thread that ended and was observed afterwards cannot change until it is
# resumed, and resumption clears ``ended_at``. The margin admits final provider
# events that arrive just after the close.
ENDED_SETTLE_SECONDS = 5.0
# A failed observation is retried at this cadence instead of once per second.
DISCONNECTED_RETRY_SECONDS = 10.0
# A snapshot is current when it was refreshed within this interval.
FRESH_SNAPSHOT_SECONDS = 15.0
# Refresh observes a binding for OBSERVATION_LEASE_SECONDS after its latest
# snapshot. Snapshots persist the touch at most every TOUCH_INTERVAL_SECONDS,
# so refresh admits touches that much older.
OBSERVATION_LEASE_SECONDS = 90.0
TOUCH_INTERVAL_SECONDS = 20.0
POLL_MAXIMUM_THREADS = 64
POLL_MAXIMUM_WAIT_SECONDS = 30.0
POLL_INTERVAL_SECONDS = 0.25


TERMINAL_STATUSES = frozenset({"idle", "completed", "interrupted", "failed"})


STATE_FIELDS = ("status", "active_turn_id", "last_turn_id", "pending_questions",
                "connected", "ended", "error", "history_available")


def _saved(text):
    """A binding's saved snapshot, or None when it is absent or unreadable."""
    try:
        value = json.loads(text) if text else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _retryable(snapshot, ended):
    """A failed observation, or an incomplete one of a still ended thread, retried at the bounded cadence.

    A resumed thread is observed at once: its active turn must be current.
    """
    return bool(snapshot and (snapshot.get("status") == "disconnected"
                              or (ended and snapshot.get("history_available") is False)))


def _settled(row, ended_at):
    """True when a binding's saved snapshot is the terminal state of an ended thread.

    Only a positively verified observation settles: a snapshot that still
    shows a running turn or an open question, one read without the saved
    history, or one saved before observations recorded history availability
    keeps being observed however old it is.
    """
    if ended_at is None or row["refreshed_at"] is None or row["refreshed_at"] < ended_at + ENDED_SETTLE_SECONDS:
        return False
    snapshot = _saved(row["snapshot_json"]) or {}
    return (snapshot.get("status") in TERMINAL_STATUSES and not snapshot.get("active_turn_id")
            and not snapshot.get("pending_questions") and snapshot.get("history_available") is True)


def parse_poll_cursors(values):
    """Parse --cursor THREAD[:AFTER[:STATE]] values into cursors and state markers."""
    cursors, states = {}, {}
    for value in values:
        thread, _, rest = value.partition(":")
        after, _, marker = rest.partition(":")
        if not thread or thread in cursors or (after and not after.isdigit()) or (marker and not after):
            raise CoordinationError("Each --cursor must be a distinct THREAD[:AFTER[:STATE]] "
                                    "with a nonnegative integer cursor.")
        cursors[thread] = int(after or 0)
        if marker:
            states[thread] = marker
    return cursors, states


def poll_settled(result, states):
    """True when a poll result already answers the caller: new events, a failure, or a new state."""
    return any(snapshot.get("failed") or snapshot.get("events")
               or (snapshot["thread_id"] in states and snapshot.get("state") != states[snapshot["thread_id"]])
               for snapshot in result["snapshots"])


UNAVAILABLE_MARKER = "0" * 16


def _change_marks(db, thread, now):
    """Change markers of one bound thread: latest event, saved state, end and freshness."""
    binding = db.execute(
        """SELECT b.snapshot_json, b.refreshed_at, s.ended_at FROM interactive_bindings b
        LEFT JOIN sessions s ON s.session_id=b.thread_id WHERE b.thread_id=?""",
        (thread,),
    ).fetchone()
    latest = db.execute(
        "SELECT seq FROM interactive_events WHERE thread_id=? ORDER BY seq DESC LIMIT 1", (thread,)
    ).fetchone()
    fresh = bool(binding and binding["refreshed_at"] and now - binding["refreshed_at"] < FRESH_SNAPSHOT_SECONDS)
    return (
        latest[0] if latest else None,
        binding["snapshot_json"] if binding else None,
        binding["ended_at"] if binding else None,
        fresh,
    )


def poll_markers(store, sender, threads):
    """Content-free change digests for a caller holding a long poll between finite reads.

    Only a query: it never creates tables or takes a writer. A thread this
    controller could not read a snapshot of (unbound, bound to another
    controller, or retired by a supervision transfer) always yields
    UNAVAILABLE_MARKER, so it reveals no activity.
    """
    if not isinstance(sender, str) or not sender:
        raise CoordinationError("A poll requires a resolved interactive controller.")
    if (not isinstance(threads, list) or not threads or len(threads) > POLL_MAXIMUM_THREADS
            or any(not isinstance(thread, str) or not thread for thread in threads)):
        raise CoordinationError(f"Poll 1–{POLL_MAXIMUM_THREADS} conversations.")
    now = store.clock()
    with store.reading(), store._connection() as db:
        # One read transaction: authorization and the digest see the same state,
        # so a transfer committed between them cannot leak later activity.
        db.execute("BEGIN DEFERRED")
        try:
            present = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('interactive_bindings','interactive_events')")}
            if len(present) < 2:
                return {thread: UNAVAILABLE_MARKER for thread in threads}
            markers = {}
            for thread in threads:
                owner = db.execute("SELECT sender_id FROM interactive_bindings WHERE thread_id=?", (thread,)).fetchone()
                # The rule snapshot() applies: bound to this controller, which no transfer retired.
                if not owner or owner["sender_id"] != sender or supervision.retired_supervisor(db, sender, thread):
                    markers[thread] = UNAVAILABLE_MARKER
                    continue
                mark = json.dumps(_change_marks(db, thread, now))
                markers[thread] = hashlib.sha256(mark.encode()).hexdigest()[:16]
            return markers
        finally:
            if db.in_transaction:
                db.rollback()


def state_marker(snapshot):
    """A short digest of a rendered snapshot's state, excluding its events."""
    material = json.dumps([snapshot.get(field) for field in STATE_FIELDS], separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()[:16]


class SessionControl:
    def __init__(self, store):
        self.store = store
        with store._connection() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS interactive_bindings (
                    thread_id TEXT PRIMARY KEY, sender_id TEXT NOT NULL,
                    touched_at REAL NOT NULL, snapshot_json TEXT, refreshed_at REAL
                );
                CREATE TABLE IF NOT EXISTS interactive_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL,
                    event_key TEXT NOT NULL, payload_json TEXT NOT NULL,
                    UNIQUE(thread_id, event_key)
                );
                CREATE INDEX IF NOT EXISTS interactive_events_thread ON interactive_events(thread_id, seq);
                CREATE TABLE IF NOT EXISTS supervisor_interrupts (
                    request_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL, requester TEXT NOT NULL,
                    reason TEXT NOT NULL, requested_at REAL NOT NULL,
                    UNIQUE(thread_id, turn_id)
                );
            """
            )
            bound = {row[0] for row in db.execute("SELECT thread_id FROM interactive_bindings")}
        existing_bound = getattr(store, "_interactive_bound_threads", None)
        if existing_bound is None:
            store._interactive_bound_threads = bound
        else:
            existing_bound.update(bound)

    @staticmethod
    def _check_controller(db, sender, thread):
        from .role_succession import unavailable
        if unavailable(db, sender) or unavailable(db, thread):
            raise CoordinationError("Interactive control unavailable during or after role succession.")

    def authorize(self, sender, thread):
        self.store.get_session(sender)
        self.store.get_session(thread)
        with self.store.reading(), self.store._connection() as db:
            self._check_controller(db, sender, thread)
            # The current supervisor: the creator unless supervision was transferred.
            created = supervision.authorizes(db, sender, thread)
            binding = db.execute(
                "SELECT sender_id FROM interactive_bindings WHERE thread_id=?",
                (thread,),
            ).fetchone()
            # A transfer revokes the retired supervisor's binding.
            stale = bool(binding) and supervision.retired_supervisor(db, binding["sender_id"], thread)
        if binding and binding["sender_id"] != sender and not (stale and created):
            raise CoordinationError(
                "Another interactive controller owns this conversation."
            )
        granted = binding is not None and binding["sender_id"] == sender and not stale
        if not created and not granted:
            raise CoordinationError(
                "Interactive controls require this conversation's current supervisor."
            )

    def adopt(self, sender, thread):
        # Explicit local CLI authority, analogous to sending another app thread
        # a user request. Grants never replace an existing interactive owner.
        self.store.get_session(sender)
        self.store.get_session(thread)
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._check_controller(db, sender, thread)
            existing = db.execute(
                "SELECT sender_id FROM interactive_bindings WHERE thread_id=?",
                (thread,),
            ).fetchone()
            if existing and existing["sender_id"] != sender:
                raise CoordinationError(
                    "Another interactive controller already owns this conversation."
                )
            db.execute(
                "INSERT OR IGNORE INTO interactive_bindings(thread_id,sender_id,touched_at) VALUES (?,?,?)",
                (thread, sender, self.store.clock()),
            )
        bound = getattr(self.store, "_interactive_bound_threads", None)
        if bound is not None:
            bound.add(thread)

    def bind(self, sender, thread):
        self.authorize(sender, thread)
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._check_controller(db, sender, thread)
            db.execute(
                """INSERT INTO interactive_bindings(thread_id,sender_id,touched_at) VALUES (?,?,?)
                ON CONFLICT(thread_id) DO UPDATE SET sender_id=excluded.sender_id,
                touched_at=excluded.touched_at""",
                (thread, sender, self.store.clock()),
            )
        bound = getattr(self.store, "_interactive_bound_threads", None)
        if bound is not None:
            bound.add(thread)

    def snapshot(self, sender, thread, after=0):
        self.authorize(sender, thread)
        if type(after) is not int or after < 0:
            raise CoordinationError("The event cursor must be a nonnegative integer.")
        with self.store.reading(), self.store._connection() as db:
            row = db.execute(
                "SELECT * FROM interactive_bindings WHERE thread_id=? AND sender_id=?",
                (thread, sender),
            ).fetchone()
            if not row:
                raise CoordinationError(
                    "Watch this conversation before reading its interactive snapshot."
                )
            events = db.execute(
                "SELECT * FROM interactive_events WHERE thread_id=? AND seq>? ORDER BY seq LIMIT 100",
                (thread, after),
            ).fetchall()
            ended_at = db.execute(
                "SELECT ended_at FROM sessions WHERE session_id=?", (thread,)
            ).fetchone()["ended_at"]
        now = self.store.clock()
        if now - row["touched_at"] >= TOUCH_INTERVAL_SECONDS:
            # Snapshots usually come from short-lived client processes. Writing
            # only when the lease would otherwise lapse keeps routine reads from
            # contending with the runtime's writer.
            with self.store.database_operation("session_control.touch", priority="background"), \
                    self.store._connection() as db:
                db.execute(
                    "UPDATE interactive_bindings SET touched_at=? WHERE thread_id=? AND touched_at<?",
                    (now, thread, now - TOUCH_INTERVAL_SECONDS),
                )
        return self._render(row, thread, after, events, ended_at)

    def _render(self, row, thread, after, events, ended_at):
        # An unreadable saved state reads as connecting until refresh replaces it.
        snapshot = _saved(row["snapshot_json"]) or {"status": "connecting", "active_turn_id": None}
        settled = _settled(row, ended_at)
        view = {
            **snapshot,
            "thread_id": thread,
            "refreshed_at": row["refreshed_at"],
            "ended": ended_at is not None,
            # A settled ended thread stays readable and resumable without the
            # once-per-second observation that live threads need.
            "connected": bool(
                settled
                or (
                    row["refreshed_at"]
                    and self.store.clock() - row["refreshed_at"] < FRESH_SNAPSHOT_SECONDS
                    and snapshot.get("status") != "disconnected"
                )
            ),
            "cursor": events[-1]["seq"] if events else after,
            "events": [
                {"seq": e["seq"], **json.loads(e["payload_json"])} for e in events
            ],
        }
        view["state"] = state_marker(view)
        return view

    def poll(self, sender, cursors, wait=0.0, states=None):
        """Snapshot several conversations in one call, optionally waiting for a change.

        ``cursors`` maps thread IDs to event cursors. ``states`` optionally maps
        thread IDs to the ``state`` marker the caller last received. The call
        returns at once when a thread has events after its cursor or a state
        other than the caller's; otherwise as soon as a thread changes, or when
        ``wait`` seconds elapse. Each thread fails independently.
        """
        states = states or {}
        if not isinstance(cursors, dict) or not cursors:
            raise CoordinationError("Poll at least one conversation.")
        if len(cursors) > POLL_MAXIMUM_THREADS:
            raise CoordinationError(f"Poll at most {POLL_MAXIMUM_THREADS} conversations per call.")
        if type(wait) not in (int, float) or not 0 <= wait <= POLL_MAXIMUM_WAIT_SECONDS:
            raise CoordinationError(f"The poll wait must be 0–{POLL_MAXIMUM_WAIT_SECONDS:g} seconds.")
        if any(type(after) is not int or after < 0 for after in cursors.values()):
            raise CoordinationError("The event cursor must be a nonnegative integer.")
        if not isinstance(states, dict) or not set(states) <= set(cursors) or any(
                not isinstance(marker, str) or len(marker) != 16 for marker in states.values()):
            raise CoordinationError("A state marker must be a 16-character value from a polled conversation.")
        deadline = time.monotonic() + wait
        results = {}
        failed = set()

        def read(thread):
            try:
                results[thread] = self.snapshot(sender, thread, cursors[thread])
            except (CoordinationError, ValueError) as exc:  # One unreadable thread fails alone.
                failed.add(thread)
                results[thread] = {"thread_id": thread, "error": str(exc), "failed": True}

        # Markers are read before the snapshots: a change between the two is
        # either in the snapshot or differs from the baseline.
        baseline = self._poll_state(list(cursors))
        for thread in cursors:
            read(thread)
        watched = [t for t in cursors if t not in failed]
        changed = any(results[t]["events"] or (t in states and results[t]["state"] != states[t]) for t in watched)
        if watched and wait > 0 and not changed:
            expected = {t: baseline[t] for t in watched}
            while time.monotonic() < deadline:
                time.sleep(min(POLL_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))
                if self._poll_state(watched) != expected:
                    break
            # Read again on a change or at timeout, so connection freshness is current.
            for thread in watched:
                read(thread)
        return {"snapshots": [results[thread] for thread in cursors]}

    def _poll_state(self, threads):
        """Read-only change markers per thread: latest event, saved state, end and freshness."""
        with self.store.reading(), self.store._connection() as db:
            return {thread: _change_marks(db, thread, self.store.clock()) for thread in threads}

    def append(self, thread, key, payload):
        with self.store.reading(), self.store._connection() as rdb:
            if not rdb.execute(
                "SELECT 1 FROM interactive_bindings WHERE thread_id=?", (thread,)
            ).fetchone():
                return
        with self.store.database_operation("session_control.append", priority="background"), self.store._connection() as db:
            if not db.execute(
                "SELECT 1 FROM interactive_bindings WHERE thread_id=?", (thread,)
            ).fetchone():
                return
            db.execute(
                "INSERT OR IGNORE INTO interactive_events(thread_id,event_key,payload_json) VALUES (?,?,?)",
                (thread, key, json.dumps(payload)),
            )

    def observe(self, method, params, *, recovered=False):
        thread = params.get("threadId")
        turn = params.get("turn") or {}
        turn_id = params.get("turnId") or turn.get("id")
        if not thread or not turn_id:
            return
        if method == "item/completed":
            item = params.get("item") or {}
            if (
                item.get("type") != "agentMessage"
                or not isinstance(item.get("text"), str)
                or not item.get("id")
            ):
                return
            if item.get("phase") not in (None, "commentary", "final_answer"):
                return
            self.append(
                thread,
                f"{turn_id}:item:{item['id']}",
                {
                    "kind": "message",
                    "turn_id": turn_id,
                    "item_id": item["id"],
                    "phase": item.get("phase"),
                    "text": item["text"][:64000],
                    "at": self.store.clock(),
                    "recovered": recovered,
                },
            )
        elif method == "turn/completed":
            for item in turn.get("items", []):
                self.observe(
                    "item/completed",
                    {"threadId": thread, "turnId": turn_id, "item": item},
                    recovered=recovered,
                )
            self.append(
                thread,
                f"{turn_id}:completed",
                {
                    "kind": "turn_completed",
                    "turn_id": turn_id,
                    "status": turn.get("status"),
                    "at": self.store.clock(),
                    "recovered": recovered,
                },
            )

    def refresh(self, sessions):
        now = self.store.clock()
        with self.store.reading(), self.store._connection() as db:
            rows = db.execute(
                """SELECT b.*, s.ended_at AS ended_at FROM interactive_bindings b
                JOIN sessions s ON s.session_id=b.thread_id
                WHERE b.touched_at>? AND (b.refreshed_at IS NULL OR b.refreshed_at<?)""",
                (now - OBSERVATION_LEASE_SECONDS - TOUCH_INTERVAL_SECONDS, now - 1),
            ).fetchall()
        from .workspaces import matches_workspace

        for row in rows:
            tid = row["thread_id"]
            with sessions.lock:
                loaded = tid in sessions.loaded
            if not loaded and _settled(row, row["ended_at"]):
                continue  # The final state of an ended thread is already saved.
            prev_snapshot = _saved(row["snapshot_json"])
            if (
                _retryable(prev_snapshot, not loaded and row["ended_at"] is not None)
                and row["refreshed_at"] is not None
                and now - row["refreshed_at"] < DISCONNECTED_RETRY_SECONDS
            ):
                continue
            record = self.store.get_session(tid)
            if not matches_workspace(record["cwd"], sessions.cwd):
                continue
            if not loaded and record["ended_at"] is None:
                continue  # Another runtime owns the native connection.
            client = record.get("client") or "codex"
            rpc = getattr(sessions, "rpc", None)
            rpc_proc = getattr(rpc, "process", None)
            provider_healthy = (
                bool(getattr(rpc, "ready", False)) and (rpc_proc is None or rpc_proc.poll() is None)
                if client == "codex"
                else True
            )
            was_disconnected = bool(prev_snapshot) and prev_snapshot.get("status") == "disconnected"
            # Observation never resumes an ended thread: saved history is its
            # complete state. Loaded threads read the native provider only to
            # recover from a missing or failed observation.
            use_snapshot = bool(
                (not loaded and record["ended_at"] is not None)
                or (
                    row["refreshed_at"] is not None
                    and not was_disconnected
                    and loaded
                    and provider_healthy
                )
            )
            try:
                value = (
                    sessions.read(tid, snapshot=True, recent=True, limit=10)
                    if use_snapshot
                    else sessions.read(tid)
                )
                turns = value.get("thread", {}).get("turns", [])
                latest = turns[-1] if turns else {}
                snapshot = {
                    "active_turn_id": value.get("activeTurn"),
                    "status": "waiting_user"
                    if value.get("requests")
                    else "running"
                    if value.get("running")
                    else latest.get("status", "idle"),
                    "pending_questions": len(value.get("requests") or []),
                    "last_turn_id": latest.get("id"),
                    "error": None,
                }
                # Without saved history the last turn's outcome is unknown. Whether a
                # turn is active is still known: an ended thread has none, and a
                # loaded thread's provider reports it. Such a snapshot never settles.
                snapshot["history_available"] = not value.get("thread", {}).get("historyUnavailable")
                if prev_snapshot is None or snapshot != prev_snapshot:
                    for turn in turns[-10:]:
                        if turn.get("status") in {"completed", "interrupted", "failed"}:
                            self.observe(
                                "turn/completed",
                                {"threadId": tid, "turn": turn},
                                recovered=True,
                            )
            except Exception as exc:
                snapshot = {
                    "active_turn_id": None,
                    "status": "disconnected",
                    "error": str(exc)[:500],
                }
            with self.store._connection() as db:
                db.execute(
                    "UPDATE interactive_bindings SET snapshot_json=?,refreshed_at=? WHERE thread_id=?",
                    (json.dumps(snapshot), self.store.clock(), tid),
                )


def supervisor_interrupted(store, thread_id, turn_id):
    """An immutable provider-boundary receipt, independent of request outcome."""
    with store.reading(), store._connection() as db:
        return db.execute("SELECT 1 FROM supervisor_interrupts WHERE thread_id=? AND turn_id=?",
                          (thread_id, turn_id)).fetchone() is not None


def validate_interrupt(control, sender, thread, payload, request_id):
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 160:
        raise CoordinationError("Supervisor interruption requires a stable request ID of 1–160 characters.")
    if set(payload) != {"expected_turn_id", "reason"}:
        raise CoordinationError("Supervisor interruption requires an exact turn ID and reason.")
    for key, limit in (("expected_turn_id", 200), ("reason", 1000)):
        if not isinstance(payload[key], str) or not payload[key].strip() or len(payload[key]) > limit:
            raise CoordinationError(f"{key} must contain 1–{limit} characters.")
    with control.store.reading(), control.store._connection() as db:
        if not supervision.authorizes(db, sender, thread):
            raise CoordinationError("Only this app agent's current supervisor can interrupt it.")
    record = control.settings(thread)
    if record["client"] not in {"codex", "claude", "antigravity"}:
        raise CoordinationError("Supervisor interruption requires a Codex, Claude, or Antigravity app conversation.")
    return record["cwd"]


def execute_interrupt(worker, request, payload):
    """Reserve one exact native interrupt before crossing the provider boundary."""
    store, sessions = worker.control.store, worker.sessions
    thread, sender, turn = request["thread_id"], request["sender_session_id"], payload["expected_turn_id"]
    with sessions._thread_lock(thread):
        validate_interrupt(worker.control, sender, thread, payload, request["request_id"])
        detail = sessions.read(thread)
        if detail.get("activeTurn") != turn or not detail.get("running"):
            raise CoordinationError("The active turn changed. Inspect the exact turn before interrupting.")
        with store.database_operation("supervisor.interrupt"), store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if not supervision.authorizes(db, sender, thread):
                raise CoordinationError("Only this app agent's current supervisor can interrupt it.")
            pending_close = (db.execute("SELECT 1 FROM sqlite_master WHERE name='thread_close_requests'").fetchone()
                             and db.execute("SELECT 1 FROM thread_close_requests WHERE thread_id=? AND status IN ('queued','closing')", (thread,)).fetchone())
            if db.execute("SELECT attention FROM work_threads WHERE thread_id=?", (thread,)).fetchone()[0] == "archived" or pending_close:
                raise CoordinationError("The conversation is closed or has a pending close request.")
            if db.execute("SELECT 1 FROM supervisor_interrupts WHERE thread_id=? AND turn_id=?", (thread, turn)).fetchone():
                raise CoordinationError("This turn already has an interrupt receipt. Inspect its request status; never retry native interruption.")
            wake = db.execute("SELECT * FROM browser_inbox_wake WHERE thread_id=?", (thread,)).fetchone()
            user_stop = db.execute("SELECT 1 FROM turn_stop_requests WHERE thread_id=? AND turn_id=?", (thread, turn)).fetchone()
            if (wake and wake["paused"] and wake["pause_kind"] == "stop") or user_stop:
                raise CoordinationError("The user stopped this turn. Supervisor interruption cannot replace user Stop intent.")
            db.execute("INSERT INTO supervisor_interrupts VALUES (?,?,?,?,?,?)",
                       (request["request_id"], thread, turn, sender, payload["reason"], store.clock()))
            sessions.inbox_wake._save_pause(db, thread, "The supervisor interrupted this turn. Inspect outcomes and queue fresh instructions.", "supervisor")
            db.execute("UPDATE browser_inbox_wake SET recovery_after_message_id=(SELECT COALESCE(MAX(id),0) FROM messages) WHERE thread_id=?", (thread,))
        sessions.queue.pause(thread, "The supervisor interrupted this turn. Review queued user input before resuming.")
        try:
            # Never use the UI interrupt path: it deliberately records user Stop.
            native = sessions._rpc(thread).request("turn/interrupt", {"threadId": thread, "turnId": turn})
        except Exception as exc:
            worker.control.complete(request["request_id"], error=str(exc), uncertain=True)
            return None
        return {"thread_id": thread, "interrupted_turn_id": turn, "interrupted_by": sender,
                "request_id": request["request_id"], "native": native}


def validate(control, sender, thread, payload):
    service = SessionControl(control.store)
    action = payload.get("action")
    adopting = action == "watch" and payload.get("adopt") is True
    if not adopting:
        service.authorize(sender, thread)
    if action not in {"watch", "submit", "interrupt"}:
        raise CoordinationError("Choose watch, submit, or interrupt.")
    allowed = (
        {"action"}
        if action == "watch"
        else {"action", "expected_turn_id", "message"}
        if action == "submit"
        else {"action", "expected_turn_id"}
    )
    if adopting:
        allowed = allowed | {"adopt"}
    if set(payload) != allowed:
        raise CoordinationError("Invalid interactive command fields.")
    if action != "watch":
        expected = payload["expected_turn_id"]
        if expected is not None and (
            not isinstance(expected, str) or not expected or len(expected) > 200
        ):
            raise CoordinationError(
                "Expected turn must be an exact turn ID or null for idle."
            )
    if action == "submit":
        text = payload["message"]
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text) > 100000
            or text.lstrip().startswith("/")
        ):
            raise CoordinationError(
                "Supply 1–100000 characters of user input, not a slash command."
            )
    record = control.settings(thread)
    if record["client"] not in {"codex", "antigravity"}:
        raise CoordinationError(
            "Interactive work requires a Codex or Antigravity app conversation."
        )
    if adopting and record["archived"]:
        raise CoordinationError("Reopen the conversation before adopting it.")
    return record["cwd"]


def execute(worker, request, payload):
    control, sessions = worker.control, worker.sessions
    service = SessionControl(control.store)
    tid, sender = request["thread_id"], request["sender_session_id"]
    if payload["action"] == "interrupt" and payload.get("expected_turn_id"):
        # A pre-upgrade queued interactive request receives the same current
        # supervisor guards as requests submitted through the new entry point.
        with control.store.reading(), control.store._connection() as db:
            supervised = supervision.authorizes(db, sender, tid)
        if supervised:
            return execute_interrupt(worker, request, {"expected_turn_id": payload["expected_turn_id"],
                "reason": "Current supervisor requested interruption through session-control."})
    if payload["action"] == "watch" and payload.get("adopt") is True:
        service.adopt(sender, tid)
    service.authorize(sender, tid)
    service.bind(sender, tid)
    if payload["action"] == "watch":
        return {"thread_id": tid, "watching": True}
    with sessions._thread_lock(tid):
        value = sessions.read(tid)
        expected = payload["expected_turn_id"]
        if value.get("activeTurn") != expected or (
            expected is None and value.get("running")
        ):
            raise CoordinationError(
                "The active turn changed. Refresh before submitting another command."
            )
        # Record uncertainty at the provider boundary. The command is never replayed.
        try:
            if payload["action"] == "submit":
                body = {"message": payload["message"]}
                if expected is not None:
                    body["expectedTurnId"] = expected
                result = sessions.send(tid, body, start_only=expected is None,
                                       provenance_label=AGENT_MESSAGE_LABEL)
            else:
                sessions.inbox_wake.pause(
                    tid,
                    "Work stopped by its controller. Send a message to continue.",
                    kind="stop",
                )
                sessions.queue.pause(tid, "Work stopped by its controller.")
                result = sessions.interrupt(tid) if expected else {"stopped": True}
        except Exception as exc:
            control.complete(request["request_id"], error=str(exc), uncertain=True)
            return None
        return {"thread_id": tid, "accepted": True, "native": result}
