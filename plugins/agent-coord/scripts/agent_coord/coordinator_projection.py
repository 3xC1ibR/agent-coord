"""Recoverable coordinator state with strict lock separation and zero delta writes.

``self.projection_lock`` serializes transport channel/cursor transitions and is
strictly separate from ``BrowserSessions.lock``. Streaming frames update
in-memory active-turn mirrors under a brief ``sessions.lock`` hold (< 0.1 ms);
the session journals what it applied (``TranscriptStore.journal_live``) and Claude
frames are appended to ``TranscriptStore.append_transport`` for adapter restore,
without touching SQLite, packing state, or running zlib compression. Durable SQLite checkpoints
occur only on lifecycle boundaries (channel open/close, turn start/completion,
approval request/resolution, outbound RPC registration, or a 5-second idle
cursor watermark), always serializing outside ``sessions.lock``.
"""
from __future__ import annotations

from collections import OrderedDict, deque
from collections.abc import Iterator
from contextlib import contextmanager
import copy
import hashlib
from itertools import islice
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid
import zlib

from .browser_persistence import capture_writes
from .attention import completed_summary, save_summary
from .history_persistence import saved_turn_status
from .output_retention import frame_outputs
from .provider_transport import ProviderCommandRejected, ProviderLaunchRejected, TransportError, content_digest
from .store import CoordinationError
from .transcript_store import JournalBusy, transcript_head

VERSION = 1
SINGLE_PAYLOAD_FORMAT = 2
PAYLOAD_FORMAT = 3
WATERMARK_INTERVAL_SECONDS = 5.0
RECEIPT_MAINTENANCE_INTERVAL_SECONDS = 10.0
RETAINED_RECEIPT_TAIL = 2000
# Older transport owners emitted this exact write receipt before looking up stdin.
LEGACY_ABSENT_PROCESS_RESULT = {"error": "Provider transport is unavailable; delivery requires review."}
LEGACY_CLOSED_WRITE = """operation='write' AND outcome='uncertain' AND result_json=?
    AND channel IN (SELECT channel FROM coordinator_channels WHERE closed=1)"""

BROWSER_FIELDS = (
    "sequence",
    "turn_revisions",
    "requests",
    "active",
    "loaded",
    "loaded_clients",
    "starting_notification_context",
    "dirty_histories",
    "history_revisions",
    "usage_recovery_attempts",
    "last_used",
    "permission_catalogs",
    "permission_effective",
)
# These maps and sets contain only IDs, names, counters, modes and times.
# The remaining fields (notably requests and catalogs) have mutable children.
_SCALAR_COLLECTIONS = frozenset({
    "turn_revisions", "active", "loaded", "loaded_clients", "dirty_histories",
    "history_revisions", "usage_recovery_attempts", "last_used", "permission_effective",
})

CLAUDE_FIELDS = (
    "options",
    "turns",
    "requests",
    "completed",
    "blocks",
    "confirmed_blocks",
    "started",
    "catalog",
    "effective_permissions",
    "stream_messages",
    "idle_triggers",
    "background",
)

# Frames longer than this may carry a complete command output (agent-coord-0c5i).
JOURNAL_FRAME_CHARACTERS = 256 * 1024

CODEX_STREAMING_METHODS = frozenset(
    {
        "item/started",
        "item/completed",
        "item/agentMessage/delta",
        "item/commandExecution/outputDelta",
        "turn/diff/updated",
        "turn/plan/updated",
        "thread/tokenUsage/updated",
        "thread/goal/cleared",
        "thread/usage/updated",
        "account/rateLimits/updated",
        "deprecationNotice",
        "mcpServer/startupStatus/updated",
        "warning",
    }
)
ACP_STREAMING_METHODS = frozenset(
    {
        "session/update",
        "item/started",
        "item/updated",
        "item/delta",
        "item/completed",
        "session/tokenUsage",
        "session/contextUsage",
    }
)
CLAUDE_STREAMING_TYPES = frozenset(
    {
        "stream_event",
        "assistant",
        "user",
        "rate_limit_event",
    }
)


def pack(value, encode_text=None):
    """Preserve integer keys and sets without accepting arbitrary object types."""
    # Most entries are scalar metadata. Check those before the container
    # cases and avoid a recursive call for ordinary string keys.
    kind = type(value)
    if kind is str:
        if encode_text is not None and len(value) >= 16384:
            return {"$text": encode_text(value)}
        return value
    if value is None or kind is int or kind is float or kind is bool:
        return value
    if isinstance(value, dict):
        return {"$map": [[k if type(k) is str and len(k) < 16384 else pack(k, encode_text),
                          pack(v, encode_text)] for k, v in value.items()]}
    if isinstance(value, set):
        return {"$set": [pack(v, encode_text) for v in value]}
    if isinstance(value, (tuple, list, deque)):
        return [pack(v, encode_text) for v in value]
    raise TypeError("Unsupported coordinator state: " + type(value).__name__)


def _checkpoint_json(state, encode_text):
    """Emit the existing packed JSON without a second full tree of containers.

    A long-lived coordinator can have thousands of entries in each map.
    Pack bounded groups so their temporary lists die before the next group
    and the JSON encoder releases the interpreter between groups.
    """
    def encode(packed):
        # pack has already recursively copied the containers into a tree.
        return json.dumps(packed, separators=(",", ":"), check_circular=False).encode()

    def section(value):
        if not isinstance(value, dict) or len(value) <= 64:
            return encode(pack(value, encode_text))
        entries = iter(value.items())
        groups = []
        while batch := dict(islice(entries, 64)):
            # Join array contents, preserving order, key types and blob references.
            groups.append(encode(pack(batch, encode_text)["$map"])[1:-1])
        return b'{"$map":[' + b','.join(groups) + b']}'

    def fields(mapping):
        pairs = []
        for key, value in mapping.items():
            # Browser and Claude are themselves collections of per-thread maps.
            data = fields(value) if mapping is state and key in ("browser", "claude") else section(value)
            pairs.append(b'[' + encode(pack(key, encode_text)) + b',' + data + b']')
        return b'{"$map":[' + b','.join(pairs) + b']}'

    return fields(state)


def _unpack_hashable(value, texts):
    if isinstance(value, list):
        return tuple(_unpack_hashable(v, texts) for v in value)
    return unpack(value, texts)


def unpack(value, texts=None):
    if isinstance(value, list):
        return [unpack(v, texts) for v in value]
    if isinstance(value, dict):
        if "$map" in value:
            return {_unpack_hashable(k, texts): unpack(v, texts) for k, v in value["$map"]}
        if "$set" in value:
            return {_unpack_hashable(v, texts) for v in value["$set"]}
        if "$text" in value:
            reference = value["$text"]
            if isinstance(reference, dict) and isinstance(reference.get("path"), str):
                raw = Path(reference["path"]).read_bytes()
                expected = reference.get("sha256")
                if expected and hashlib.sha256(raw).hexdigest() != expected:
                    raise TransportError("Saved coordinator external payload failed integrity verification.")
                return raw.decode("utf-8", "surrogatepass")
            if texts is not None:
                if isinstance(reference, list):
                    return "".join(texts[digest] for digest in reference)
                return texts[reference]
        raise ValueError("Unknown coordinator state representation")
    return value


# A query has no adapter transition to recover. Its caller and future live
# only in this process. Its ID cannot alias a numeric command after restart.
CODEX_QUERY_PREFIX = "ribbon-query-"


def codex_query(method, params):
    return (method in ("thread/loaded/list", "thread/turns/list")
            or (method == "thread/list" and "includedThreadIds" in params)
            or (method == "thread/read" and params.get("includeTurns") is False))


def _query_id(message):
    identity = message.get("id")
    if not isinstance(identity, str) or not identity.startswith(CODEX_QUERY_PREFIX):
        return False
    suffix = identity[len(CODEX_QUERY_PREFIX):]
    return len(suffix) == 32 and all(c in "0123456789abcdef" for c in suffix)


def is_streaming_frame(provider: str, stream: str, message: dict | None) -> bool:
    """Return True when a transport frame is a pure streaming delta/item update."""
    if stream == "stderr":
        return True
    if stream == "eof":
        return False
    if not isinstance(message, dict):
        return True
    if "id" in message:
        return False
    if provider == "codex":
        method = str(message.get("method") or "")
        # Codex announces an idle snapshot on resume, even for an
        # unchanged thread. Only turn/completed ends a running turn.
        if method == "thread/status/changed":
            params = message.get("params")
            return (isinstance(params, dict) and "turnId" not in params
                    and params.get("status") == {"type": "idle"})
        return method.endswith(("/delta", "/outputDelta")) or method in CODEX_STREAMING_METHODS
    if provider == "claude":
        kind = str(message.get("type") or "")
        if kind == "system":
            # A change to the live background tasks commits with its saved record.
            return message.get("subtype") not in {"init", "background_tasks_changed"} and not message.get("permissionMode")
        return kind in CLAUDE_STREAMING_TYPES
    if provider in ("antigravity", "kimi", "muse"):
        method = str(message.get("method") or "")
        return method.endswith(("/delta", "/outputDelta")) or method in ACP_STREAMING_METHODS
    return False


class ProcessHandle:
    """Process identity only; the transport owner retains the actual Popen object."""

    def __init__(self, pid):
        self.pid = pid
        self.returncode = None

    def poll(self):
        return self.returncode


class CoordinatorProjection:
    def __init__(self, sessions, client):
        self.sessions, self.store, self.client = sessions, sessions.store, client
        self.projection_lock = threading.RLock()
        self.lock = self.projection_lock
        self.cursor = 0
        self.durable_cursor = 0
        # Highest transport sequence applied to adapter memory. A checkpoint
        # records it so restore replays only later live-journal frames.
        self.applied_sequence = 0
        self._dirty_cursor = False
        self._last_watermark = time.monotonic()
        self._last_receipt_maintenance = time.monotonic()
        self._receipt_maintenance_requested = False
        self._transport_supports_receipt_retirement: bool | None = None
        self.stopped = threading.Event()
        self.command_delivered = threading.Event()
        self.worker = None
        self.channels = {}
        self.error = None
        self.delivery_error = None
        # A recovery pass reads its pending rows once. A delivery that fails
        # afterwards must keep reconciliation scheduled for the next pass.
        self._delivery_failure_lock = threading.Lock()
        self._delivery_failures = 0
        # Launch specifications awaiting an outcome. They carry the user's
        # exported credentials, so only their digests are saved.
        self._launches: dict[str, dict] = {}
        self.unloaded_observation = None
        self.restored_completions = deque()
        self.in_event = threading.local()
        self._publication_lock = threading.Lock()
        self._pending_publications: list[tuple[int, str]] = []
        self._last_publication_flush = time.monotonic()
        self._external_texts_lock = threading.Lock()
        self._external_texts: OrderedDict[int, tuple[str, dict]] = OrderedDict()
        self._active_blob_names: set[str] = set()
        with self.store._connection() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS coordinator_projection (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL,
                transport_instance TEXT NOT NULL, cursor INTEGER NOT NULL, state BLOB NOT NULL)"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS coordinator_commands (
                command_id TEXT PRIMARY KEY, channel TEXT NOT NULL, operation TEXT NOT NULL,
                value_json TEXT NOT NULL, outcome TEXT NOT NULL, result_json TEXT)"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS coordinator_events (
                sequence INTEGER PRIMARY KEY, event_json TEXT NOT NULL)"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS coordinator_channels (
                channel TEXT PRIMARY KEY, provider TEXT NOT NULL, thread_id TEXT,
                role TEXT NOT NULL, pid INTEGER, closed INTEGER NOT NULL DEFAULT 0)"""
            )
            # Earlier versions kept the launch environment of an uncertain open.
            db.execute("""UPDATE coordinator_commands SET value_json='{}'
                WHERE operation='open' AND outcome != 'pending' AND value_json != '{}'""")

    def owns_provider(self, provider: str, thread_id: str | None = None) -> bool:
        """Return True if a live transport channel is attached for provider (/ thread_id)."""
        with self.projection_lock:
            for entry in self.channels.values():
                if entry.get("closed"):
                    continue
                if entry.get("provider") != provider:
                    continue
                if provider != "codex" and entry.get("thread_id") != thread_id:
                    continue
                return True
            return False

    def state(self, *, durable=False, published_completions=()):
        """Snapshot adapter & browser metadata under brief in-memory locks."""
        sessions = self.sessions
        with self.projection_lock:
            channels_snapshot = {
                name: {
                    "pid": entry["process"].pid,
                    "provider": entry["provider"],
                    "thread_id": entry.get("thread_id"),
                    "closed": entry.get("closed", False),
                    "role": entry.get("role", "main"),
                    "returncode": entry["process"].returncode,
                }
                for name, entry in self.channels.items()
            }
        with sessions.claude.lock:
            claude = {}
            for name in CLAUDE_FIELDS:
                if name == "completed":
                    continue
                if durable and name == "blocks":
                    claude["blocks"] = {
                        identity: {
                            index: (
                                {"id": item["id"]}
                                if isinstance(item, dict) and "id" in item
                                else copy.deepcopy(item)
                            )
                            for index, item in blocks.items()
                        }
                        for identity, blocks in sessions.claude.blocks.items()
                    }
                else:
                    claude[name] = copy.deepcopy(getattr(sessions.claude, name))
            claude["completed"] = {
                identity: copy.deepcopy(turn)
                for identity, turn in sessions.claude.completed.items()
                if identity not in published_completions
            }
        with sessions.lock:
            browser = {}
            for name in BROWSER_FIELDS:
                value = getattr(sessions, name)
                browser[name] = value.copy() if name in _SCALAR_COLLECTIONS else copy.deepcopy(value)
            if not durable:
                render_outputs = getattr(sessions, "_render_outputs_locked", None)
                if render_outputs is not None:
                    render_outputs()
                browser["histories"] = copy.deepcopy(sessions.histories)
            events = [] if durable else list(sessions.events)
            watchdog = {
                identity: {
                    name: None if durable and name == "transcripts" else copy.deepcopy(value)
                    for name, value in observed.items()
                }
                for identity, observed in sessions.watchdog.observed.items()
            }
            # RuntimeExecution publishes flat records by replacement. Copy
            # each record for snapshot isolation without visiting every scalar.
            permissions = {tid: record.copy() if type(record) is dict else copy.deepcopy(record)
                           for tid, record in sessions.execution.permissions.items()}
            turn_waits = {tid: record.copy() for tid, record in getattr(sessions.execution, "turn_waits", {}).items()}
            queue_owner = sessions.queue.owner
            schedule_start = sessions.schedules.started_at
            codex_state = {
                "next_id": sessions.rpc.next_id,
                "ready": sessions.rpc.ready,
                "initialized_response": getattr(sessions.rpc, "initialized_response", False),
                "pending_methods": copy.deepcopy(getattr(sessions.rpc, "pending_methods", {})),
            }
            history_codex = (
                {
                    "next_id": sessions.history_rpc.next_id,
                    "ready": sessions.history_rpc.ready,
                    "initialized_response": sessions.history_rpc.initialized_response,
                    "pending_methods": copy.deepcopy(sessions.history_rpc.pending_methods),
                }
                if getattr(sessions, "history_rpc", None) is not None
                else None
            )
        return {
            "version": VERSION,
            "covered_sequence": max(self.applied_sequence, self.cursor),
            "browser": browser,
            "events": events,
            "claude": claude,
            "codex": codex_state,
            "history_codex": history_codex,
            "channels": channels_snapshot,
            "permissions": permissions,
            "turn_waits": turn_waits,
            "watchdog": watchdog,
            "queue_owner": queue_owner,
            "schedule_start": schedule_start,
        }

    def restore(self, state, *, rollback_waits: set[str] | None = None):
        """Restore a handover in full, or undo a failed event and its wait transitions."""
        if state["version"] != VERSION:
            raise TransportError("Coordinator projection version is incompatible.")
        sessions = self.sessions
        with sessions.claude.lock:
            for name, value in state["claude"].items():
                setattr(sessions.claude, name, copy.deepcopy(value))
            for identity, blocks in sessions.claude.blocks.items():
                items = {
                    item["id"]: item
                    for item in sessions.claude.turns.get(identity, {}).get("items", [])
                }
                for index, item in list(blocks.items()):
                    blocks[index] = items.get(item["id"], item)
        with sessions.lock:
            if rollback_waits is not None:
                # A rollback also reverses changes to the active and request
                # maps. Restore those waits together, leaving independent
                # settlements on unchanged turns intact.
                active = state["browser"]["active"]
                requests = state["browser"]["requests"]
                rollback_waits = rollback_waits.union(
                    tid for tid in active.keys() | sessions.active.keys() if active.get(tid) != sessions.active.get(tid)
                )
                for key in requests.keys() ^ sessions.requests.keys():
                    request = requests[key] if key in requests else sessions.requests[key]
                    if thread_id := (request.get("params") or {}).get("threadId"):
                        rollback_waits.add(thread_id)
            for name, value in state["browser"].items():
                # Only settings and accepted input write these observations.
                # Restore both views on handover, but a failed provider event
                # must not undo a concurrent observation since its snapshot.
                if rollback_waits is not None and name == "permission_effective":
                    continue
                if name not in {"sequence", "histories"}:
                    setattr(sessions, name, copy.deepcopy(value))
            if "histories" in state["browser"]:
                sessions.histories = copy.deepcopy(state["browser"]["histories"])
            events = deque(copy.deepcopy(state["events"]), maxlen=1500)
            with sessions.events_changed:
                sessions._inflight_sequences.clear()
                sessions.events = events
                sessions.sequence = max(
                    state["browser"]["sequence"],
                    events[-1]["seq"] if events else 0,
                )
            sessions.rpc.next_id = state["codex"]["next_id"]
            sessions.rpc.ready = state["codex"]["ready"]
            sessions.rpc.initialized_response = state["codex"].get("initialized_response", False)
            sessions.rpc.pending_methods = state["codex"].get("pending_methods", {})
            if rollback_waits is None:
                sessions.execution.permissions = copy.deepcopy(state["permissions"])
                # Older projections omit waits and keep the accounting read
                # from the database at startup.
                if isinstance(state.get("turn_waits"), dict):
                    sessions.execution.turn_waits = copy.deepcopy(state["turn_waits"])
            else:
                for tid in rollback_waits:
                    if tid in state["turn_waits"]:
                        sessions.execution.turn_waits[tid] = copy.deepcopy(state["turn_waits"][tid])
                    else:
                        sessions.execution.turn_waits.pop(tid, None)
            sessions.watchdog.restore_observations(copy.deepcopy(state["watchdog"]))
        with self.projection_lock:
            for channel, entry in state["channels"].items():
                if channel in self.channels:
                    self.channels[channel]["closed"] = entry.get("closed", False)
                    self.channels[channel]["process"].returncode = entry.get("returncode")

    def _encode_large_text(self, value: str) -> dict[str, str]:
        """Store >= 16 KB strings once in transcripts/_projection/ so SQLite checkpoints stay tiny."""
        key = id(value)
        with self._external_texts_lock:
            cached = self._external_texts.get(key)
            if cached is not None and cached[0] is value and Path(cached[1]["path"]).is_file():
                self._external_texts.move_to_end(key)
                return cached[1]
        raw = value.encode("utf-8", "surrogatepass")
        digest = hashlib.sha256(raw).hexdigest()
        blob_dir = Path(self.store.database_path).expanduser().resolve().parent / "transcripts" / "_projection"
        blob_dir.mkdir(parents=True, exist_ok=True)
        blob_path = blob_dir / f"{digest}.blob"
        if not blob_path.is_file():
            temp_path = blob_dir / f"{digest}.{uuid.uuid4().hex}.tmp"
            fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, raw)
            finally:
                os.close(fd)
            os.replace(temp_path, blob_path)
        ref = {"path": str(blob_path), "sha256": digest}
        with self._external_texts_lock:
            self._external_texts[key] = (value, ref)
            self._external_texts.move_to_end(key)
            while len(self._external_texts) > 64:
                self._external_texts.popitem(last=False)
        return ref

    def _encode_checkpoint(self, *, inline: bool = True, pending_plans=()):
        """Build serialized projection bytes completely outside sessions.lock."""
        del inline
        pending_status: dict[tuple[str, str], str] = {}
        for _, _, plan in pending_plans:
            for row in plan.get("upserts", ()):
                pending_status[(row[0], row[2])] = row[3]
        completions = {}
        with self.sessions.claude.lock:
            claude_completed = dict(self.sessions.claude.completed)
        for identity, completed in claude_completed.items():
            if completed and completed.get("status") in {"completed", "failed", "interrupted"}:
                turn_id = completed.get("id")
                saved = (
                    pending_status.get((identity, turn_id))
                    if turn_id is not None and (identity, turn_id) in pending_status
                    else (saved_turn_status(self.store, identity, turn_id) if turn_id is not None else None)
                )
                if saved == completed["status"]:
                    completions[identity] = {turn_id: completed["status"]}
        referenced_blobs: set[str] = set()

        def record_text(value: str) -> dict[str, str]:
            ref = self._encode_large_text(value)
            referenced_blobs.add(Path(ref["path"]).name)
            return ref

        snapshot = self.state(durable=True, published_completions=completions)
        encoded = zlib.compress(_checkpoint_json(snapshot, record_text), level=1)
        self._pending_blob_names = referenced_blobs
        return completions, encoded

    def load(self):
        with self.store.reading(), self.store._connection() as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            row = db.execute("SELECT * FROM coordinator_projection WHERE singleton=1").fetchone()
            if row is None:
                return
            if (
                row["version"] not in (VERSION, SINGLE_PAYLOAD_FORMAT, PAYLOAD_FORMAT)
                or row["transport_instance"] != self.client.record["instance"]
            ):
                raise TransportError("The saved coordinator projection does not match the surviving transport.")
            has_payloads = (
                row["version"] != VERSION
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coordinator_projection_payloads'"
                ).fetchone()
            )
            payloads = (
                db.execute("SELECT digest, compressed FROM coordinator_projection_payloads").fetchall()
                if has_payloads
                else []
            )
        texts = {}
        for digest, compressed in payloads:
            data = zlib.decompress(compressed)
            if hashlib.sha256(data).hexdigest() != digest:
                raise TransportError("Saved coordinator payload failed integrity verification.")
            texts[digest] = data.decode("utf-8", "surrogatepass")
        state = unpack(json.loads(zlib.decompress(row["state"])), texts)
        self.restore(state)
        covered = state.get("covered_sequence")
        self.applied_sequence = max(covered or 0, row["cursor"] or 0)
        self.restored_completions = deque(
            (identity, turn["id"], turn["status"])
            for identity, turn in self.sessions.claude.completed.items()
        )
        self.sessions.histories = {}
        self.sessions.dirty_histories.clear()

        # Replay any non-empty live.jsonl delta tails onto active Claude turn mirrors
        # while keeping BrowserSessions.histories lazy until first access/event.
        claude = self.sessions.claude
        for tid in list(claude.turns):
            if not tid:
                continue
            stream_state: dict = {}
            seed = {"message_id": claude.stream_messages.get(tid), "blocks": claude.blocks.get(tid) or {},
                    "confirmed": claude.confirmed_blocks.get(tid) or set()}
            # Frames the saved state already reflects, and frames the transport
            # redelivers after the durable cursor, must not apply twice.
            reconstructed = self.store.transcripts.replay_transport_turn(
                tid, base_turn=claude.turns.get(tid), stream_state=stream_state, stream_seed=seed,
                after_sequence=covered, through_sequence=row["cursor"],
            )
            if reconstructed is None:
                continue
            with claude.lock:
                claude.turns[tid] = reconstructed
                # Later deltas must update the reconstructed items, and a
                # message the journal started after the checkpoint continues.
                items = {item.get("id"): item for item in reconstructed.get("items", []) if isinstance(item, dict)}
                if stream_state:
                    claude.blocks[tid] = stream_state["blocks"]
                    claude.confirmed_blocks[tid] = set(stream_state["confirmed"])
                    claude.stream_messages[tid] = stream_state["message_id"]
                else:
                    claude.blocks[tid] = {
                        index: items.get(item.get("id"), item) if isinstance(item, dict) else item
                        for index, item in claude.blocks.get(tid, {}).items()
                    }

        with self.store.reading(), self.store._connection() as db:
            rows = db.execute("SELECT event_json FROM coordinator_events ORDER BY sequence").fetchall()
        if rows:
            events = deque((json.loads(item[0]) for item in rows), maxlen=1500)
            with self.sessions.events_changed:
                self.sessions.events = events
                self.sessions.sequence = max(self.sessions.sequence, events[-1]["seq"])
        self.cursor = self.durable_cursor = row["cursor"]
        self._dirty_cursor = False
        self.recover_commands(operations={"open"})
        with self.store.reading(), self.store._connection() as db:
            records = db.execute(
                """SELECT c.*, o.outcome AS launch_outcome FROM coordinator_channels c
                LEFT JOIN coordinator_commands o ON o.command_id = 'open:' || c.channel
                AND o.channel = c.channel AND o.operation = 'open'"""
            ).fetchall()
        channels = copy.deepcopy(state["channels"])
        for record in records:
            channels.setdefault(record["channel"], {}).update(dict(record))
        for channel, entry in channels.items():
            if entry.get("pid") is None:
                if entry.get("closed") and entry.get("launch_outcome") == "rejected":
                    continue
                raise TransportError(
                    "Provider launch has an uncertain outcome; retained transport requires review."
                )
            if entry.get("closed"):
                process = self.attach(
                    channel,
                    entry["pid"],
                    lambda _: None,
                    provider=entry["provider"],
                    thread_id=entry.get("thread_id"),
                )
                process.returncode = 0
                self.channels[channel]["closed"] = True
                continue
            if entry["provider"] == "codex":
                if entry.get("role", "main") == "history":
                    from .codex_app_server import CodexRPC

                    adapter = self.sessions.history_rpc = CodexRPC(self.store, lambda _: None)
                    for name, value in (state.get("history_codex") or {}).items():
                        setattr(adapter, name, value)
                else:
                    adapter = self.sessions.rpc
                adapter.channel = channel
                adapter.process = self.attach(channel, entry["pid"], adapter._message, provider="codex")
                adapter.process.returncode = entry.get("returncode")
            elif entry["provider"] == "claude":
                from .claude_code import ClaudeConnection

                identity = entry["thread_id"]
                connection = ClaudeConnection.attach(
                    self.store,
                    lambda message, identity=identity: self.sessions.claude._message(identity, message),
                    identity,
                    channel,
                    entry["pid"],
                )
                self.sessions.claude.connections[identity] = connection
            elif entry["provider"] in ("antigravity", "kimi", "muse"):
                adapter = getattr(self.sessions, entry["provider"], None)
                if adapter is not None and hasattr(adapter, "attach_channel"):
                    adapter.attach_channel(
                        entry["thread_id"],
                        channel,
                        entry["pid"],
                        returncode=entry.get("returncode"),
                    )
        with self.store._connection() as db:
            db.execute(
                "UPDATE browser_message_queue SET owner=? WHERE owner=? AND state='queued'",
                (self.sessions.queue.owner, state["queue_owner"]),
            )
        self.sessions.schedules.started_at = state["schedule_start"]
        # After reattaching the adapters, reconcile interrupted answers by
        # receipt only, before publishing restored waits or admitting retries.
        self.recover_commands(operations={"answer"})
        self.sessions.execution.open_restored_waits()

    def retained_turns(self, coordinator, previous_transport):
        """Verify attached turns before starting the committed candidate's event reader.

        Loading a checkpoint reconstructs handles, not process liveness. Status
        must confirm the new fence and cover exactly the restored event prefix.
        An unread event could be a resolution, completion or EOF.
        """
        sessions, client = self.sessions, self.client
        if (self.worker is not None or self.error or self.delivery_error or not sessions.admission.paused
                or not sessions.active or sessions.closed or sessions.admission.inflight
                or client.coordinator != coordinator
                or previous_transport.get("instance") != client.record["instance"]
                or previous_transport.get("pid") != client.record["pid"]
                or previous_transport.get("epoch") != client.epoch - 1):
            return {}
        # Optional metadata must not consume the activation deadline.
        status = client.call("status", timeout=0.25)
        if (not isinstance(status, dict) or not isinstance(status.get("channels"), list)
                or status.get("instance") != client.record["instance"] or status.get("pid") != client.record["pid"]
                or status.get("coordinator") != coordinator or status.get("epoch") != client.epoch
                or status.get("sequence") != self.cursor):
            return {}
        running = {row["channel"]: row["pid"] for row in status["channels"]
                   if isinstance(row, dict) and isinstance(row.get("channel"), str) and row.get("state") == "running"
                   and type(row.get("pid")) is int and row["pid"] > 0 and row.get("pgid") == row["pid"]}
        retained = {}
        # Admissions and event projection are still paused. Do not open,
        # initialize or query a provider to reconstruct missing evidence.
        for tid, turn_id in sessions.active.items():
            if not turn_id:
                continue
            if tid in sessions.claude.turns:
                turn = sessions.claude.turns[tid]
                adapter = sessions.claude.connections.get(tid)
                if (turn.get("id") != turn_id or turn.get("status") != "inProgress"
                        or not adapter or adapter.closed or sessions.loaded_clients.get(tid, "claude") != "claude"):
                    continue
                provider = "claude"
            elif (sessions.loaded_clients.get(tid) == "codex" and tid in sessions.loaded
                  and sessions.rpc.ready and not sessions.rpc.closed):
                provider, adapter = "codex", sessions.rpc
            else:
                continue
            entry = self.channels.get(adapter.channel)
            if (entry and entry["provider"] == provider and entry["role"] == "main" and not entry["closed"]
                    and entry["thread_id"] == (tid if provider == "claude" else None)
                    and entry["process"] is adapter.process and adapter.process.returncode is None
                    and running.get(adapter.channel) == adapter.process.pid):
                retained[tid] = (turn_id, provider)
        return retained

    def attach(self, channel, pid, callback, *, stderr_callback=None, provider, thread_id=None):
        process = ProcessHandle(pid)
        role = (
            "history"
            if provider == "codex" and getattr(callback, "__self__", None) is not self.sessions.rpc
            else "main"
        )
        with self.projection_lock:
            self.channels[channel] = {
                "process": process,
                "callback": callback,
                "stderr_callback": stderr_callback,
                "provider": provider,
                "thread_id": thread_id,
                "role": role,
                "closed": False,
            }
        return process

    def open(self, channel, args, env, cwd, callback, *, stderr_callback=None, provider, thread_id=None):
        identity = "open:" + channel
        value = {"args": args, "env": env, "cwd": cwd}
        role = (
            "history"
            if provider == "codex" and getattr(callback, "__self__", None) is not self.sessions.rpc
            else "main"
        )
        with self.projection_lock:
            completions, encoded = self._encode_checkpoint()
            value_json = json.dumps({"specification": content_digest(value)})
            self._launches[identity] = value
            try:
                with self.store.database_operation("coordinator.open"), self.store._connection() as db:
                    self._save(db, encoded, self.cursor)
                    db.execute(
                        "INSERT INTO coordinator_channels(channel,provider,thread_id,role) VALUES (?,?,?,?)",
                        (channel, provider, thread_id, role),
                    )
                    db.execute(
                        "INSERT INTO coordinator_commands VALUES (?,?,?,?, 'pending',NULL)",
                        (identity, channel, "open", value_json),
                    )
            except BaseException:
                self._launches.pop(identity, None)
                raise
            self._finish_checkpoint(completions, self.cursor)
        result = self.deliver(identity, channel, "open", value)
        return self.attach(
            channel,
            result["pid"],
            callback,
            stderr_callback=stderr_callback,
            provider=provider,
            thread_id=thread_id,
        )

    def _finish_checkpoint(self, completions: dict, cursor: int) -> None:
        if getattr(self, "_transport_covered", False):
            self._transport_covered = False
            if getattr(self, "_transport_written", False):
                self._transport_written = False
                self.store.transcripts.truncate_transport()
        for identity, outcome in completions.items():
            self.sessions.claude.discard_persisted_completion(identity, outcome)
        self.durable_cursor = cursor
        self._dirty_cursor = False
        self._last_watermark = time.monotonic()
        keep = getattr(self, "_pending_blob_names", None)
        if keep is not None:
            self._active_blob_names = set(keep)
            blob_dir = Path(self.store.database_path).expanduser().resolve().parent / "transcripts" / "_projection"
            if blob_dir.is_dir():
                try:
                    for entry in os.scandir(blob_dir):
                        if entry.name.endswith(".blob") and entry.name not in keep:
                            try:
                                os.unlink(entry.path)
                            except OSError:
                                pass
                except OSError:
                    pass

    def publication(self, event):
        value = (event["seq"], json.dumps(event))
        now = time.monotonic()
        with self._publication_lock:
            self._pending_publications.append(value)
            pending_count = len(self._pending_publications)
            due = pending_count >= 256 or (now - self._last_publication_flush) >= 0.50
        if not due:
            return
        persistence = getattr(self.sessions, "persistence", None)
        if persistence is not None and not persistence.stopped:
            try:
                persistence.submit(
                    self.flush_publications,
                    key="__coordinator_publications__",
                    coalesce="publications",
                    required=False,
                    blocks_input=False,
                )
                return
            except RuntimeError:
                pass
        self.flush_publications()

    def _drain_pending_publications(self) -> list[tuple[int, str]]:
        with self._publication_lock:
            if not self._pending_publications:
                return []
            rows = sorted(self._pending_publications, key=lambda item: item[0])
            self._pending_publications.clear()
            self._last_publication_flush = time.monotonic()
            return rows

    def flush_publications(self) -> None:
        rows = self._drain_pending_publications()
        if not rows:
            return
        with self.store.database_operation("coordinator.publication", priority="background"), self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._publish_rows(db, rows)

    def buffer_publication(self, event):
        """Buffer an event during a projected batch so sequence numbers are assigned atomically."""
        if not getattr(self.in_event, "active", False):
            return False
        self.in_event.publications.append(dict(event))
        return True

    @staticmethod
    def _publish_rows(db, rows):
        if rows:
            db.executemany("INSERT OR REPLACE INTO coordinator_events VALUES (?,?)", rows)
            db.execute("DELETE FROM coordinator_events WHERE sequence <= ?", (rows[-1][0] - 1500,))

    def _save(self, db, encoded: bytes, cursor: int):
        # Once committed, the saved adapter state reflects every journaled transport frame.
        self._transport_covered = True
        pending_pubs = self._drain_pending_publications()
        if pending_pubs:
            self._publish_rows(db, pending_pubs)
        db.execute(
            "INSERT OR REPLACE INTO coordinator_projection VALUES (1,?,?,?,?)",
            (VERSION, self.client.record["instance"], cursor, encoded),
        )
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='coordinator_projection_payloads'"
        ).fetchone():
            db.execute("DELETE FROM coordinator_projection_payloads")

    def _prepare_dirty_history_plans(self) -> list[tuple[str, int, dict]]:
        with self.sessions.lock:
            dirty_ids = [tid for tid in self.sessions.dirty_histories if tid in self.sessions.histories]
            save_snapshot = getattr(self.sessions, "_save_snapshot_locked", self.sessions._snapshot_for_save_locked)
            snapshots = {tid: save_snapshot(tid) for tid in dirty_ids}
        prepared = []
        for tid, (snap, rev) in snapshots.items():
            # The projection waits for the journal; it holds no lock a journal writer needs.
            plan = self.store.transcripts.prepare_turns_write(tid, snap, journal_wait=None)
            # Computed outside the transaction, as direct history saves do.
            plan["completion_summary"] = completed_summary(snap)
            prepared.append((tid, rev, plan))
        return prepared

    def _commit_history_plan(self, db, tid: str, plan: dict) -> None:
        """Commit a history plan and its completion summary in one transaction."""
        self.store.transcripts.commit_turns_index(db, plan)
        summary = plan.get("completion_summary")
        if summary:
            save_summary(db, tid, *summary)

    def _finalize_dirty_history_plans(self, prepared_plans: list[tuple[str, int, dict]]) -> None:
        for tid, rev, plan in prepared_plans:
            self.store.transcripts.finalize_turns_commit(plan)
            with self.sessions.lock:
                if self.sessions.history_revisions.get(tid) == rev:
                    self.sessions.dirty_histories.discard(tid)
                self.sessions._release_unopened_history_locked(tid)
            if plan.get("finalized_turns"):
                self.store.search_store.enqueue_turns(tid, plan["finalized_turns"])

    @contextmanager
    def _checkpoint_transaction(self, operation, *, inline=False):
        # The history worker can finish a save between file staging and writer admission.
        # Restage against its new revision before invoking any boundary callbacks.
        for _ in range(8):
            plans = self._prepare_dirty_history_plans()
            try:
                with self.store._writer.measure_request("provider.prepare_event_checkpoint"):
                    completions, encoded = self._encode_checkpoint(inline=inline, pending_plans=plans)
                with self.store.database_operation(operation), self.store._connection() as db:
                    if plans:
                        db.execute("PRAGMA synchronous=FULL")
                    db.execute("BEGIN IMMEDIATE")
                    if any(transcript_head(db, tid)[0] != plan["base_revision"] for tid, _, plan in plans):
                        continue
                    yield db, plans, completions, encoded
                    return
            finally:
                for _, _, plan in plans:
                    plan["lease"].close()
        raise JournalBusy("Transcript revisions kept changing during provider checkpoint preparation.")

    def checkpoint(self, *, inline=False):
        with self.projection_lock:
            with self._checkpoint_transaction("coordinator.checkpoint", inline=inline) as checkpoint:
                db, prepared_plans, completions, encoded = checkpoint
                for plan_tid, _, plan in prepared_plans:
                    self._commit_history_plan(db, plan_tid, plan)
                self._save(db, encoded, self.cursor)
            self._finalize_dirty_history_plans(prepared_plans)
            self._finish_checkpoint(completions, self.cursor)

    def _persist_watermark(self) -> None:
        with self.projection_lock:
            if not self._dirty_cursor:
                return
            target_cursor = self.cursor
            completions, encoded = self._encode_checkpoint()
            with self.store.database_operation("coordinator.watermark", priority="background"), self.store._connection() as db:
                updated = db.execute(
                    "UPDATE coordinator_projection SET cursor = ? WHERE singleton = 1 AND transport_instance = ?",
                    (target_cursor, self.client.record["instance"]),
                ).rowcount
                if not updated:
                    self._save(db, encoded, target_cursor)
            self._finish_checkpoint(completions, target_cursor)
        with self.store._writer.measure_request("provider.acknowledge_events"):
            self.client.call("acknowledge_events", cursor=self.durable_cursor, retain_after=self.durable_cursor)

    def maintain_receipts(
        self,
        *,
        force: bool = False,
        retain_count: int = RETAINED_RECEIPT_TAIL,
        max_batches: int = 4,
    ) -> dict[str, int | bool]:
        """Retire acknowledged terminal transport receipts and prune local command history in bounded batches."""
        now = time.monotonic()
        if (
            not force
            and not self._receipt_maintenance_requested
            and (now - self._last_receipt_maintenance) < RECEIPT_MAINTENANCE_INTERVAL_SECONDS
        ):
            return {"remote_retired": 0, "local_retired": 0, "has_more": False}
        self._receipt_maintenance_requested = False
        remote_retired = 0
        remote_has_more = False
        if self._transport_supports_receipt_retirement is not False:
            status = self.client.call("status")
            if not isinstance(status, dict) or not status.get("receipt_retirement"):
                self._transport_supports_receipt_retirement = False
            else:
                self._transport_supports_receipt_retirement = True
                retention = status.get("retention") if isinstance(status.get("retention"), dict) else {}
                receipt_count = retention.get("receipt_count", 0)
                cutoff = retention.get("max_receipt_rowid", 0)
                if (
                    isinstance(receipt_count, int)
                    and isinstance(cutoff, int)
                    and receipt_count > retain_count
                    and cutoff > retain_count
                ):
                    # Causality invariant: cutoff (M1) is observed from transport strictly before
                    # reading pending coordinator_commands (M2). Since every command commits
                    # 'pending' locally (T1) before inserting into transport (T2), every command
                    # with transport rowid <= cutoff that still requires reconciliation is in pending_ids.
                    with self.store.reading(), self.store._connection() as db:
                        pending_ids = [
                            row[0]
                            for row in db.execute(
                                "SELECT command_id FROM coordinator_commands WHERE outcome = 'pending'"
                            ).fetchall()
                        ]
                    if len(pending_ids) <= 10_000:
                        with self.store._writer.measure_request("provider.retire_receipts"):
                            for _ in range(max_batches):
                                result = self.client.call(
                                    "retire_receipts",
                                    up_to_rowid=cutoff,
                                    retain_count=retain_count,
                                    exclude_command_ids=pending_ids,
                                    limit=512,
                                )
                                batch_retired = int(result.get("retired", 0))
                                remote_retired += batch_retired
                                remote_has_more = bool(result.get("has_more"))
                                if not remote_has_more or batch_retired == 0:
                                    break
        local_retired = 0
        local_has_more = False
        local_limit = 2048
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM coordinator_commands").fetchone()
            needs_local_prune = bool(row and row[0] > retain_count and row[1] > retain_count)
        if needs_local_prune:
            with self.store.database_operation("coordinator.prune_commands", priority="background"), self.store._connection() as db:
                cursor = db.execute(
                    """DELETE FROM coordinator_commands
                       WHERE rowid IN (
                           SELECT rowid FROM coordinator_commands
                           WHERE rowid <= COALESCE((SELECT MAX(rowid) - ? FROM coordinator_commands), 0)
                             AND outcome IN ('written', 'rejected')
                             AND (
                                 (operation = 'write' AND command_id NOT LIKE 'initialized:%')
                                 OR NOT EXISTS (
                                     SELECT 1 FROM coordinator_channels c
                                     WHERE c.channel = coordinator_commands.channel
                                       AND (c.closed = 0 OR c.pid IS NULL)
                                 )
                             )
                           ORDER BY rowid ASC
                           LIMIT ?
                       )""",
                    (retain_count, local_limit),
                )
                local_retired = max(0, cursor.rowcount)
                local_has_more = local_retired >= local_limit
        has_more = remote_has_more or local_has_more
        done = time.monotonic()
        if has_more:
            self._last_receipt_maintenance = done - RECEIPT_MAINTENANCE_INTERVAL_SECONDS + 0.5
        else:
            self._last_receipt_maintenance = done
        return {
            "remote_retired": remote_retired,
            "local_retired": local_retired,
            "has_more": has_more,
        }

    def _answer_prefix(self, channel, key, request):
        params = request["params"]
        entry = self.channels.get(channel)
        if not entry or entry["role"] != "main":
            return None
        adapter = (self.sessions.claude.connections.get(params["threadId"])
                   if entry["provider"] == "claude" else self.sessions.rpc)
        if getattr(adapter, "channel", None) != channel:
            return None
        # Bind only the request's own fields. A turnless Claude request can be
        # followed by a new turn before its receipt settles; the active turn
        # would change the binding and leave an answered request actionable.
        binding = (self.client.record["instance"], channel, key, params["threadId"],
                   params.get("turnId"), request["method"], request["id"])
        return "answer:" + hashlib.sha256(json.dumps(binding).encode()).hexdigest() + ":"

    def write(self, channel, message, *, answer_key=None):
        self.write_registered(channel, lambda: message, answer_key=answer_key)

    def write_registered(self, channel, register, *, answer_key=None):
        """Register adapter state and command intent, then deliver outside locks."""
        with self.store._writer.measure_request("provider.register_command"), self.projection_lock:
            with self.sessions.lock:
                message = register()
                if answer_key is not None:
                    request = self.sessions.requests.get(answer_key)
                    prefix = self._answer_prefix(channel, answer_key, request) if request else None
                    if not prefix or self.channels[channel]["closed"]:
                        raise CoordinationError("This request is no longer pending in this session.")
                    params = request["params"]
                    active = self.sessions.active.get(params["threadId"])
                    if active and params.get("turnId") and active != params["turnId"]:
                        raise CoordinationError("This request belongs to a different turn.")
            value = {"data": json.dumps(message) + "\n"}
            if getattr(self.in_event, "active", False):
                if answer_key is not None:
                    raise CoordinationError("A browser answer cannot be submitted by a provider event.")
                identity = f"{self.client.record['instance']}:{self.in_event.sequence}:{self.in_event.command_index}"
                self.in_event.command_index += 1
                self.in_event.commands.append((identity, channel, "write", json.dumps(value)))
                return
            identity = "initialized:" + channel if message.get("method") == "initialized" else uuid.uuid4().hex
            # Keep the intent and transport receipt even for read-only RPCs.
            # Only numeric commands change the saved Codex counter/methods.
            query = (answer_key is None and _query_id(message)
                     and self.channels[channel]["provider"] == "codex"
                     and codex_query(message.get("method"), message.get("params") or {}))
            if not query:
                with self.store._writer.measure_request("provider.prepare_command_checkpoint"):
                    completions, encoded = self._encode_checkpoint()
            if answer_key is not None:
                # One fresh transport identity per explicit attempt. Keep the
                # binding, never the user's decision or private answer text.
                identity = prefix + identity
                value_json = json.dumps({"key": answer_key, "epoch": self.client.epoch,
                                         "submitted_at": self.store.clock()})
            else:
                value_json = json.dumps(value)
            with self.store.database_operation("coordinator.command"), self.store._connection() as db:
                if answer_key is not None and db.execute(
                    "SELECT 1 FROM coordinator_commands WHERE command_id GLOB ? AND outcome != 'rejected' LIMIT 1",
                    (prefix + "*",),
                ).fetchone():
                    raise CoordinationError("Previous answer delivery is unresolved. Review it before answering again.")
                if not query:
                    self._save(db, encoded, self.cursor)
                db.execute(
                    "INSERT OR IGNORE INTO coordinator_commands VALUES (?,?,?,?, 'pending',NULL)",
                    (identity, channel, "write", value_json),
                )
            if not query:
                self._finish_checkpoint(completions, self.cursor)
        with self.store._writer.measure_request("provider.deliver_command"):
            self.deliver(identity, channel, "write", value, answer_key=answer_key)

    def deliver(self, identity, channel, operation, value, *, answer_key=None):
        try:
            result = self.client.call(
                "command", command_id=identity, channel=channel, operation=operation, value=value
            )
            self.command_delivered.set()
        except ProviderCommandRejected as error:
            # A negative admission is terminal. Leaving it pending would replay
            # a refused user command when capacity or the coordinator recovers.
            self._record_outcome(identity, channel, operation,
                                 {"outcome": "rejected", "result": {"error": str(error)}})
            if "receipt capacity" in str(error).lower():
                self._receipt_maintenance_requested = True
                self.command_delivered.set()
            raise
        except Exception:
            self._report_delivery_failure(
                "Provider command acknowledgement was lost; its retained outcome is being reconciled."
            )
            raise
        state, detail = self._record_outcome(identity, channel, operation, result, answer_key=answer_key)
        if state == "rejected":
            rejection = ProviderLaunchRejected if operation == "open" else ProviderCommandRejected
            raise rejection(detail["error"])
        if state != "written":
            message = "Provider delivery is uncertain; the command will not be replayed."
            self._report_delivery_failure(message)
            raise TransportError(message)
        return detail

    def _report_delivery_failure(self, message):
        with self._delivery_failure_lock:
            self._delivery_failures += 1
            self.delivery_error = message

    def _unstarted_channels(self):
        try:
            channels = self.client.call("status")["channels"]
        except TransportError:
            return set()
        return {c["channel"] for c in channels if c["state"] == "closed" and c["pid"] is None}

    def _commit_written_answer(self, identity, channel, key, result_json, submitted_at):
        # Until this transaction commits, the pending row protects the
        # transport receipt from retirement. Afterwards even a legacy reader
        # sees the settled checkpoint before either receipt can be pruned.
        sessions = self.sessions
        with self.projection_lock:
            with sessions.claude.lock, sessions.lock:
                request = sessions.requests.get(key)
                prefix = self._answer_prefix(channel, key, request) if request else None
                if prefix and identity.startswith(prefix):
                    thread_id = request["params"]["threadId"]
                    del sessions.requests[key]
                    if self.channels[channel]["provider"] == "claude":
                        sessions.claude.requests.pop(request["id"], None)
                    turn_id = request["params"].get("turnId")
                    if not turn_id or sessions.active.get(thread_id) == turn_id:
                        sessions.execution.capture(thread_id, wait_ended_at=submitted_at)
                    sessions._publish("browser/requests", {"threadId": thread_id})
            completions, encoded = self._encode_checkpoint()
            with self.store.database_operation("coordinator.answer"), self.store._connection() as db:
                self._save(db, encoded, self.cursor)
                db.execute("""UPDATE coordinator_commands SET outcome='written', result_json=?, value_json='{}'
                              WHERE command_id=? AND outcome='pending'""", (result_json, identity))
            self._finish_checkpoint(completions, self.cursor)

    def _record_outcome(self, identity, channel, operation, receipt, *, unstarted_channels=None,
                        answer_key=None, submitted_at=None):
        state = receipt["outcome"]
        detail = receipt.get("result")
        retained_result = None
        if isinstance(detail, str):
            try:
                detail = json.loads(detail)
            except json.JSONDecodeError:
                retained_result, detail, state = detail, None, "uncertain"
        if (
            operation == "open"
            and state == "uncertain"
            and isinstance(detail, dict)
            and str(detail.get("error", "")).startswith("[Errno 2] No such file or directory: ")
        ):
            if unstarted_channels is None:
                unstarted_channels = self._unstarted_channels()
            if channel in unstarted_channels:
                state = "rejected"
        if operation == "write" and state == "uncertain" and detail == LEGACY_ABSENT_PROCESS_RESULT:
            # A retained older broker can still answer a new command after cutover.
            state = "rejected"
        if answer_key is not None and state == "writing":
            return state, detail  # Keep the pending intent until the transport finishes.
        if state not in {"written", "rejected"}:
            state = "uncertain"
        result_json = retained_result if retained_result is not None else json.dumps(detail)
        if answer_key is not None and state == "written":
            try:
                self._commit_written_answer(identity, channel, answer_key, result_json, submitted_at)
            except Exception:
                self._report_delivery_failure("Written answer checkpoint failed; reconciling the retained receipt.")
                raise
            return state, detail
        with self.store.database_operation("coordinator.command_outcome"), self.store._connection() as db:
            db.execute(
                """UPDATE coordinator_commands SET outcome=?, result_json=?,
                value_json=CASE WHEN operation='open' OR ? IN ('written','rejected') THEN '{}' ELSE value_json END
                WHERE command_id=?""",
                (state, result_json, state, identity),
            )
            if operation == "open" and state == "written":
                db.execute("UPDATE coordinator_channels SET pid=? WHERE channel=?", (detail["pid"], channel))
            elif operation == "open" and state == "rejected":
                db.execute("DELETE FROM coordinator_channels WHERE channel=? AND pid IS NULL", (channel,))
        if operation == "open":
            self._launches.pop(identity, None)
        return state, detail

    def _recover_answer(self, row):
        intent = json.loads(row["value_json"])
        with self.sessions.lock:
            if intent["key"] in self.sessions._answers_in_flight:
                return
        outcome = self.client.call("outcome", command_id=row["command_id"])
        if outcome["outcome"] == "absent":
            # A delayed request can still arrive under the current fence.
            # Only a later epoch proves it can no longer be accepted.
            if self.client.epoch <= intent["epoch"]:
                return
            outcome = {"outcome": "rejected", "result": {"error": "No answer was accepted before handover."}}
        self._record_outcome(row["command_id"], row["channel"], "write", outcome,
                             answer_key=intent["key"], submitted_at=intent["submitted_at"])

    def recover_commands(self, *, operations=None):
        repair_launches = operations == {"open"}
        with self._delivery_failure_lock:
            observed_failures = self._delivery_failures
        with self.store.reading(), self.store._connection() as db:
            if operations == {"answer"}:
                # Avoid loading unrelated command payloads again at startup.
                pending = db.execute("""SELECT command_id,channel,value_json FROM coordinator_commands
                    WHERE command_id GLOB 'answer:*' AND outcome='pending' ORDER BY rowid""").fetchall()
                if not pending:
                    return
            else:
                pending = db.execute(
                    """SELECT command_id,channel,operation,outcome,result_json,
                    CASE WHEN outcome='pending' THEN value_json END AS value_json FROM coordinator_commands o
                    WHERE outcome='pending' OR (? AND outcome='uncertain' AND operation='open'
                    AND command_id='open:' || channel AND instr(result_json, '[Errno 2] No such file or directory: ')>0
                    AND NOT EXISTS (SELECT 1 FROM coordinator_channels c WHERE c.channel=o.channel AND c.pid IS NOT NULL))
                    """,
                    (repair_launches,),
                ).fetchall()
        unstarted_channels = None
        for row in pending:
            if row["command_id"].startswith("answer:"):
                if operations is None or "answer" in operations:
                    self._recover_answer(row)
                continue
            if operations is not None and row["operation"] not in operations:
                continue
            if row["outcome"] == "uncertain":
                if unstarted_channels is None:
                    unstarted_channels = self._unstarted_channels()
                if row["channel"] in unstarted_channels:
                    self._record_outcome(
                        row["command_id"],
                        row["channel"],
                        "open",
                        {"outcome": "uncertain", "result": row["result_json"]},
                        unstarted_channels=unstarted_channels,
                    )
                continue
            # Read the launch before its receipt: a concurrent delivery that
            # settles in between has a retained receipt and is not absent.
            launch = self._launches.get(row["command_id"])
            outcome = self.client.call("outcome", command_id=row["command_id"])
            if outcome["outcome"] == "absent":
                value = json.loads(row["value_json"])
                if row["operation"] == "open" and "env" not in value:
                    if launch is None:
                        # The coordinator that held this environment ended before
                        # the transport accepted the launch, and its fence is
                        # superseded. No process exists. The next request for the
                        # conversation launches one with a current environment.
                        self._record_outcome(row["command_id"], row["channel"], "open", {
                            "outcome": "rejected",
                            "result": {"error": "The provider launch was not accepted before the coordinator ended."}})
                        continue
                    value = launch
                try:
                    self.deliver(row["command_id"], row["channel"], row["operation"], value)
                except ProviderCommandRejected:
                    pass
                continue
            deadline = time.monotonic() + 10
            while outcome["outcome"] == "writing" and time.monotonic() < deadline:
                time.sleep(0.02)
                outcome = self.client.call("outcome", command_id=row["command_id"])
            self._record_outcome(row["command_id"], row["channel"], row["operation"], outcome)
        # Retain ambiguous pipe writes and lost acknowledgements. Historical
        # receipts are repaired only with the original error and a closed channel.
        parameters = (json.dumps(LEGACY_ABSENT_PROCESS_RESULT),)
        unresolved = """SELECT 1 FROM coordinator_commands WHERE outcome IN ('uncertain','writing')
                        OR (outcome='pending' AND command_id GLOB 'answer:*') LIMIT 1"""
        with self.store.reading(), self.store._connection() as db:
            uncertain = db.execute(unresolved).fetchone()
            repair = uncertain and db.execute(
                "SELECT 1 FROM coordinator_commands WHERE " + LEGACY_CLOSED_WRITE + " LIMIT 1", parameters
            ).fetchone()
        if repair:
            with self.store.database_operation("coordinator.reconcile_closed_writes"), self.store._connection() as db:
                db.execute("UPDATE coordinator_commands SET outcome='rejected', value_json='{}' WHERE "
                           + LEGACY_CLOSED_WRITE, parameters)
                uncertain = db.execute(unresolved).fetchone()
        with self._delivery_failure_lock:
            if uncertain:
                self.delivery_error = (
                    "A retained provider command has uncertain delivery; review its outcome before sending again."
                )
            elif self._delivery_failures == observed_failures:
                self.delivery_error = None
            # Otherwise a delivery failed after this pass read its pending
            # rows. Its command is still pending; the next pass reconciles it.

    def close_channel(self, channel):
        if getattr(self.sessions, "transport_handover", False):
            return
        self.client.command(channel, "close", {})
        self._mark_closed(channel)

    def close_exited_channel(self, channel):
        if getattr(self.sessions, "transport_handover", False):
            raise CoordinationError(
                "Codex app-server stopped during a coordinator handover; "
                "the replacement coordinator starts it again."
            )
        retained = self.client.call("status").get("channels", [])
        if any(entry["channel"] == channel and entry["state"] != "closed" for entry in retained):
            self.client.command(channel, "close", {})
        self._mark_closed(channel)

    def _mark_closed(self, channel):
        with self.projection_lock:
            if channel in self.channels:
                self.channels[channel]["closed"] = True
                self.channels[channel]["process"].returncode = 0
            with self.store._connection() as db:
                db.execute("UPDATE coordinator_channels SET closed=1 WHERE channel=?", (channel,))

    def after_commit(self, callback):
        if getattr(self.in_event, "active", False):
            self.in_event.completions.append(callback)
        else:
            callback()

    def project(self, event):
        self.project_batch([event])

    def _resolve_event_thread_id(self, entry: dict, message: dict | None) -> str | None:
        tid = entry.get("thread_id")
        if tid:
            return tid
        if isinstance(message, dict):
            params = message.get("params")
            if isinstance(params, dict) and isinstance(params.get("threadId"), str):
                return params["threadId"]
        return None

    def project_batch(self, events):
        if not events:
            return
        decoded = []
        for event in events:
            message = None
            if event["stream"] == "stdout":
                try:
                    message = json.loads(event["data"])
                except ValueError:
                    logging.getLogger(__name__).warning(
                        "Ignoring malformed provider frame at sequence %s", event["sequence"]
                    )
            elif event["stream"] == "error":
                # The request that was waiting for this output can only time out.
                logging.getLogger(__name__).error(
                    "Provider output was discarded on channel %s at sequence %s: %s",
                    event["channel"], event["sequence"], event["data"])
            decoded.append((event, message))
        while decoded:
            decoded = self._process_decoded_slice(decoded)
            if decoded is None:
                break
        if self.durable_cursor > 0:
            with self.store._writer.measure_request("provider.acknowledge_events"):
                self.client.call(
                    "acknowledge_events",
                    cursor=self.durable_cursor,
                    retain_after=self.durable_cursor,
                )

    def _process_decoded_slice(self, decoded):
        with self.projection_lock:
            decoded = [(event, message) for event, message in decoded if event["sequence"] > self.cursor]
            if not decoded:
                return None

            # Fast path for leading streaming frames: update in-memory state under brief
            # sessions.lock (< 0.1 ms), append to live.jsonl, zero SQLite writes!
            first_event, first_message = decoded[0]
            first_entry = self.channels.get(first_event["channel"])
            if first_entry is None:
                raise TransportError("Event belongs to a transport missing from the saved adapter state.")
            # A pure query reply can only complete a process-local future.
            # Keep earlier frames replayable until the next normal checkpoint
            # or watermark. Never treat a provider request as a reply.
            if (first_entry["provider"] == "codex" and first_event["stream"] == "stdout"
                    and isinstance(first_message, dict) and "method" not in first_message
                    and ("result" in first_message or "error" in first_message) and _query_id(first_message)):
                if not first_entry.get("closed"):
                    first_entry["callback"](first_message)
                self.cursor = first_event["sequence"]
                self._dirty_cursor = True
                return decoded[1:] or None

            if not first_entry.get("closed") and is_streaming_frame(
                first_entry["provider"], first_event["stream"], first_message
            ) and not self._opens_provider_turn(first_entry, first_message):
                streaming_count = 0
                # Claude frames for the transport journal, which a restored adapter replays.
                transport_appends: list[tuple[str, dict]] = []
                in_memory_events: list[dict] = []
                for event, message in decoded:
                    entry = self.channels.get(event["channel"])
                    if entry is None:
                        raise TransportError("Event belongs to a transport missing from the saved adapter state.")
                    if not entry.get("closed") and (not is_streaming_frame(
                        entry["provider"], event["stream"], message
                    ) or self._opens_provider_turn(entry, message)):
                        break
                    streaming_count += 1
                    if entry.get("closed"):
                        self.cursor = event["sequence"]
                        self._dirty_cursor = True
                        continue
                    tid = self._resolve_event_thread_id(entry, message)
                    if tid and self.sessions._captures_history(tid) and tid not in self.sessions.histories:
                        self.sessions._load_history_unlocked(tid)
                    event, message = self._bounded_frame(entry, event, message)

                    self.in_event.active = True
                    self.in_event.publications = []
                    self.in_event.commands = []
                    self.in_event.completions = []
                    self.in_event.sequence = event["sequence"]
                    self.applied_sequence = max(self.applied_sequence, event["sequence"])
                    self.in_event.command_index = 0
                    try:
                        if event["stream"] == "stderr":
                            stderr_cb = entry.get("stderr_callback")
                            if stderr_cb is not None:
                                stderr_cb(event["data"])
                        elif event["stream"] == "stdout" and isinstance(message, dict):
                            entry["callback"](message)
                    except Exception as exc:
                        entry["isolated_error"] = str(exc)
                        logging.getLogger(__name__).exception(
                            "Isolated callback failure on channel %s at sequence %s",
                            event["channel"],
                            event["sequence"],
                        )
                    finally:
                        self.in_event.active = False

                    if self.in_event.commands or self.in_event.completions:
                        # An outbound command or commit waiter during a stream frame commits durably.
                        if in_memory_events:
                            self.sessions.publish_batch(in_memory_events)
                        self._append_transport(transport_appends)
                        prepared_plans = self._prepare_dirty_history_plans()
                        completions, encoded = self._encode_checkpoint(pending_plans=prepared_plans)
                        reserved_pubs: list[dict] = []
                        try:
                            with self.store.database_operation("coordinator.project"), self.store._connection() as db:
                                if prepared_plans:
                                    db.execute("PRAGMA synchronous=FULL")
                                db.execute("BEGIN IMMEDIATE")
                                for plan_tid, _, plan in prepared_plans:
                                    self._commit_history_plan(db, plan_tid, plan)
                                db.executemany(
                                    "INSERT OR IGNORE INTO coordinator_commands VALUES (?,?,?,?,'pending',NULL)",
                                    self.in_event.commands,
                                )
                                self._save(db, encoded, event["sequence"])
                                reserved_pubs = self.sessions.reserve_event_sequences(self.in_event.publications)
                                if reserved_pubs:
                                    self._publish_rows(db, [(pub["seq"], json.dumps(pub)) for pub in reserved_pubs])
                        except Exception:
                            if reserved_pubs:
                                self.sessions.abort_reserved_events(reserved_pubs)
                            raise
                        self._finalize_dirty_history_plans(prepared_plans)
                        self.cursor = event["sequence"]
                        if reserved_pubs:
                            self.sessions.commit_reserved_events(reserved_pubs)
                        self._finish_checkpoint(completions, event["sequence"])
                        pending_cmds = list(self.in_event.commands)
                        pending_cbs = list(self.in_event.completions)
                        for cb in pending_cbs:
                            cb()
                        for cmd_id, ch, op, val in pending_cmds:
                            self.deliver(cmd_id, ch, op, json.loads(val))
                        return decoded[streaming_count:] or None

                    in_memory_events.extend(self.in_event.publications)
                    if tid and entry.get("provider") == "claude" and event["stream"] == "stdout" \
                            and isinstance(message, dict):
                        transport_appends.append((tid, event))
                    self.cursor = event["sequence"]
                    self._dirty_cursor = True

                if in_memory_events:
                    self.sessions.publish_batch(in_memory_events)
                self._append_transport(transport_appends)
                return decoded[streaming_count:] or None

            # Boundary event path (turn/started, turn/completed, approvals, eof, RPC reply).
            return self._commit_boundary_event(decoded)

    def _bounded_frame(self, entry, event, message):
        """Shorten an oversized Codex item or turn frame before it is applied and journaled.

        The live journal then holds the bounded frame, with the stored output's
        size, instead of a copy of the complete output.
        """
        data = event.get("data")
        if (entry.get("provider") != "codex" or event.get("stream") != "stdout" or not isinstance(message, dict)
                or not isinstance(data, str) or len(data) <= JOURNAL_FRAME_CHARACTERS):
            return event, message
        retain = getattr(self.sessions, "retained_provider_message", None)
        retained = retain(message) if retain is not None else message
        if retained is message:
            return event, message
        flush = getattr(self.sessions, "flush_streaming_outputs", None)
        tid = self._resolve_event_thread_id(entry, message)
        started = self._frame_streaming_items(retained)
        if not self._frame_outputs_stored(retained):
            # The complete frame is applied: the session stores its output again and, failing
            # that, journals the output on evidence lines before the shortened frame.
            return event, message
        # Streaming outputs the bounded frame starts must be on disk before it is acknowledged.
        if started and flush is not None and tid and flush(tid, items=started) is False:
            # Applied complete, as above; the journal keeps the outputs it starts on evidence
            # lines while no file holds them.
            keep = getattr(self.sessions, "journal_frame_evidence", None)
            if keep is not None:
                params = message.get("params") if isinstance(message.get("params"), dict) else {}
                keep(frame_outputs(params, {item_id for _, item_id in started}))
            return event, message
        return {**event, "data": json.dumps(retained, ensure_ascii=False, separators=(",", ":"))}, retained

    def _append_transport(self, appends: list[tuple[str, dict]]) -> None:
        """Journal applied Claude frames until the adapter state that reflects them is saved."""
        for tid, event in appends:
            self.store.transcripts.append_transport(tid, event)
            self._transport_written = True

    @staticmethod
    def _frame_streaming_items(message: dict) -> set:
        """(turn, item) identities of shortened outputs a frame leaves streaming."""
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        turn_id = str(params.get("turnId") or turn.get("id") or "")
        items = [params["item"]] if isinstance(params.get("item"), dict) else []
        items.extend(entry for entry in turn.get("items") or [] if isinstance(entry, dict))
        return {(turn_id, str(entry.get("id"))) for entry in items
                if isinstance(entry.get("outputRetention"), dict) and "storedBytes" not in entry["outputRetention"]
                and "contentSha256" not in entry["outputRetention"]}

    @staticmethod
    def _frame_outputs_stored(message: dict) -> bool:
        """Whether every complete output a provider frame carries has a stored copy.

        A record with ``contentSha256`` describes a complete value that could not be
        stored; streaming outputs are written by their own files.
        """
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        item, turn = params.get("item"), params.get("turn")
        items = [item] if isinstance(item, dict) else []
        if isinstance(turn, dict):
            items.extend(entry for entry in turn.get("items") or [] if isinstance(entry, dict))
        for entry in items:
            record = entry.get("outputRetention")
            if isinstance(record, dict) and "contentSha256" in record and "storedBytes" not in record:
                return False
        return True

    def _opens_provider_turn(self, entry, message) -> bool:
        """Whether a Claude frame starts a response while no turn is active.

        A kept-alive Claude process continues on its own after a background
        task finishes. The frame that opens that turn takes the transactional
        boundary path, so the turn, its start bookkeeping and the cursor
        commit together and a failed commit is retried as a boundary.
        """
        if entry.get("provider") != "claude" or entry.get("closed") or not isinstance(message, dict):
            return False
        if message.get("parent_tool_use_id"):
            return False
        kind = message.get("type")
        event = message.get("event") if isinstance(message.get("event"), dict) else {}
        if kind != "assistant" and not (kind == "stream_event" and event.get("type") == "message_start"):
            return False
        tid = self._resolve_event_thread_id(entry, message)
        return bool(tid) and tid not in self.sessions.claude.turns

    def _commit_boundary_event(self, decoded):
        event, message = decoded[0]
        entry = self.channels.get(event["channel"])
        if entry is None:
            raise TransportError("Event belongs to a transport missing from the saved adapter state.")
        tid = self._resolve_event_thread_id(entry, message)
        if tid and self.sessions._captures_history(tid) and tid not in self.sessions.histories:
            self.sessions._load_history_unlocked(tid)

        before = self.state(durable=True)
        before_applied = self.applied_sequence
        event, message = self._bounded_frame(entry, event, message)
        render_outputs = getattr(self.sessions, "_render_outputs_locked", None)
        with self.sessions.lock:
            before_events = list(self.sessions.events)
            before_has_tid = tid in self.sessions.histories if tid else False
            if before_has_tid and render_outputs is not None:
                render_outputs(tid)
            before_tid_history = copy.deepcopy(self.sessions.histories[tid]) if before_has_tid else None
        wait_changes: set[str] = set()
        try:
            with self.sessions.execution.track_wait_changes(wait_changes), capture_writes() as writes:
                self.in_event.active = True
                self.in_event.publications = []
                self.in_event.commands = []
                self.in_event.completions = []
                self.in_event.sequence = event["sequence"]
                self.applied_sequence = max(self.applied_sequence, event["sequence"])
                self.in_event.command_index = 0
                if not entry.get("closed"):
                    try:
                        if event["stream"] == "stderr":
                            stderr_cb = entry.get("stderr_callback")
                            if stderr_cb is not None:
                                stderr_cb(event["data"])
                        elif event["stream"] == "stdout" and isinstance(message, dict):
                            entry["callback"](message)
                        elif event["stream"] == "eof":
                            entry["process"].returncode = 1
                            if entry["provider"] == "codex":
                                entry["callback"]({"method": "bridge/disconnected", "params": {}})
                            elif entry["provider"] in ("antigravity", "kimi", "muse"):
                                entry["callback"](
                                    {"method": "disconnected", "params": {"error": "Provider transport closed."}}
                                )
                            else:
                                entry["callback"](
                                    {"type": "disconnected", "error": "Provider transport closed."}
                                )
                    except sqlite3.Error:
                        raise
                    except Exception as exc:
                        entry["isolated_error"] = str(exc)
                        logging.getLogger(__name__).exception(
                            "Isolated boundary callback failure on channel %s at sequence %s",
                            event["channel"],
                            event["sequence"],
                        )

            reserved_pubs: list[dict] = []
            try:
                with self._checkpoint_transaction("coordinator.project") as checkpoint:
                    db, prepared_plans, completions, encoded = checkpoint
                    with self.store.sharing_transaction(db):
                        for callback, required in writes:
                            if not required:
                                db.execute("SAVEPOINT optional_projection")
                            try:
                                result = callback()
                                if isinstance(result, Iterator):
                                    for _ in result:
                                        pass
                            except Exception:
                                if required:
                                    raise
                                db.execute("ROLLBACK TO SAVEPOINT optional_projection")
                                logging.getLogger(__name__).exception("Optional projected bookkeeping failed")
                            finally:
                                if not required:
                                    db.execute("RELEASE SAVEPOINT optional_projection")
                        for plan_tid, _, plan in prepared_plans:
                            self._commit_history_plan(db, plan_tid, plan)
                        db.executemany(
                            "INSERT OR IGNORE INTO coordinator_commands VALUES (?,?,?,?,'pending',NULL)",
                            self.in_event.commands,
                        )
                        self._save(db, encoded, event["sequence"])
                        reserved_pubs = self.sessions.reserve_event_sequences(self.in_event.publications)
                        if reserved_pubs:
                            self._publish_rows(db, [(pub["seq"], json.dumps(pub)) for pub in reserved_pubs])
            except Exception:
                if reserved_pubs:
                    self.sessions.abort_reserved_events(reserved_pubs)
                raise

            self._finalize_dirty_history_plans(prepared_plans)

            self.cursor = event["sequence"]
            if reserved_pubs:
                self.sessions.commit_reserved_events(reserved_pubs)
            self._finish_checkpoint(completions, event["sequence"])
            commands = list(self.in_event.commands)
            completion_callbacks = list(self.in_event.completions)
        except Exception:
            before["events"] = before_events
            self.restore(before, rollback_waits=wait_changes)
            self.applied_sequence = before_applied
            if tid:
                with self.sessions.lock:
                    if before_has_tid:
                        # A restored record that no longer matches its output file is not
                        # served: downloads verify the size and SHA-256 of the open file.
                        self.sessions.histories[tid] = before_tid_history
                    else:
                        self.sessions.histories.pop(tid, None)
                    journal_state = getattr(self.sessions, "_journal_state", None)
                    if journal_state is not None:
                        # The journal forgets the undone frame too; it is applied again.
                        self.store.transcripts.rewind_live(tid, state=journal_state(tid))
                self.store.transcripts.drain_live(tid)
            raise
        finally:
            self.unloaded_observation = None
            self.in_event.active = False

        for callback in completion_callbacks:
            callback()
        for identity, channel, operation, value in commands:
            self.deliver(identity, channel, operation, json.loads(value))
        return decoded[1:] or None

    def start(self):
        self.recover_commands()
        self.stopped.clear()
        self.worker = threading.Thread(target=self._run, name="provider-projection", daemon=True)
        self.worker.start()
        rpc = self.sessions.rpc
        process = getattr(rpc, "process", None)
        if process is not None and process.poll() is None and not rpc.ready:
            with self.sessions.admission.enter(maintenance=True):
                rpc.start()

    def reconcile_restored_completion(self):
        identity, turn_id, status = self.restored_completions.popleft()
        if status not in {"completed", "failed", "interrupted"}:
            return
        try:
            saved = saved_turn_status(self.store, identity, turn_id)
        except (ValueError, sqlite3.Error):
            logging.getLogger(__name__).warning("Retaining an unverified recovery turn", exc_info=True)
            return
        if saved == status:
            self.sessions.claude.discard_persisted_completion(identity, {turn_id: status})

    def _run(self):
        while not self.stopped.is_set():
            try:
                if self.restored_completions:
                    self.reconcile_restored_completion()
                if self.delivery_error and time.monotonic() >= getattr(self, "next_reconciliation", 0):
                    self.next_reconciliation = time.monotonic() + 1
                    self.recover_commands()
                self.command_delivered.clear()
                response = self.client.call("events", after=self.cursor, wait=True)
                events = response["events"]
                if self.stopped.is_set():
                    return
                if events:
                    with self.store._writer.measure_request("provider.apply_events"):
                        self.project_batch(events)
                elif (
                    self._dirty_cursor
                    and time.monotonic() - self._last_watermark >= WATERMARK_INTERVAL_SECONDS
                ):
                    self._persist_watermark()
                if (
                    self._receipt_maintenance_requested
                    or (time.monotonic() - self._last_receipt_maintenance) >= RECEIPT_MAINTENANCE_INTERVAL_SECONDS
                ):
                    try:
                        urgent = self._receipt_maintenance_requested
                        self.maintain_receipts(max_batches=16 if urgent else 4)
                    except Exception:
                        logging.getLogger(__name__).warning("Transport receipt maintenance deferred", exc_info=True)
                        self._last_receipt_maintenance = time.monotonic()
                self.error = None
                if not events and not response.get("event_wait"):
                    self.command_delivered.wait(0.02)
            except Exception as error:
                self.error = str(error)
                logging.getLogger(__name__).exception("Provider projection paused at cursor %s", self.cursor)
                self.stopped.wait(0.25)

    def freeze(self):
        self.stopped.set()
        self.command_delivered.set()
        if self.worker is not None:
            self.worker.join(timeout=10)
            if self.worker.is_alive():
                raise TransportError("Provider projection did not reach its transaction boundary.")
        if self.error:
            raise TransportError("Provider projection is not healthy: " + self.error)
        # Streaming output files are published so the next runtime continues them.
        checkpoint_outputs = getattr(self.sessions, "checkpoint_streaming_outputs", None)
        if checkpoint_outputs is not None:
            checkpoint_outputs()
        with self.sessions.events_changed:
            tail_events = [
                (event["seq"], json.dumps(event))
                for event in self.sessions.events
                if isinstance(event, dict) and isinstance(event.get("seq"), int)
            ]
        if tail_events:
            with self._publication_lock:
                self._pending_publications.extend(tail_events)
        self.checkpoint(inline=True)
        # What that commit queued for the live journals (retirements, new journals) is written
        # now, so this runtime changes no journal after the next one begins.
        drain_all_live = getattr(self.store.transcripts, "drain_all_live", None)
        if drain_all_live is not None:
            drain_all_live()
