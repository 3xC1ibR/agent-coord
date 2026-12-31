"""Local browser conversations, backed by Codex's stdio app-server protocol.

Codex owns conversation history. Our small index associates browser-created
threads with repositories; coordination state continues to live in the store.
"""
from __future__ import annotations

import functools
import json
import copy
import logging
import os
import shlex
import sqlite3
import subprocess
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Callable

from .context import client_environment
from .permission_modes import (CLAUDE_MODES, codex_effective_mode, codex_modes, codex_options, is_legacy_yolo,
                               legacy_mode, requested_mode, selected_mode, selection, validate_mode)
from .database_writer import send_stage
from .store import CoordinationError, CoordinationStore, _json_scopes
from .browser_queue import BrowserMessageQueue
from .thread_inventory import WAKE_PAUSES, has_table, wake_acknowledged, wake_attention_key, wake_fields
from .inventory_projection import entity_tag, list_card
from .conversation_residency import Resident, releasable, released_families
from .history_window import RECENT_TURNS, defer_completed_turn_work, recent_view
from .history_persistence import (HistoryPersistence, SavedHistoryWindows, ensure_schema as ensure_history_schema,
                                  read_history)
from .transcript_store import LIVE_MARK_FIELD, JournalBusy, SavedHistory, migrate_if_needed
from .output_retention import (RECEIVED_DIGEST_FIELD, RETAINED_FIELDS, RETENTION_FIELD, REVISION_FIELD,
                               OutputAccumulator, apply_display, handle_digest,
                               is_display, mark_stored, oversized, promote_checkpoint, retain_item, retain_turn,
                               frame_outputs, unmark_stored, unstored_output_items, stale_output_refresh)
from .browser_persistence import BrowserPersistence
from . import instruction_bindings
from .thread_usage import codex_totals
from .app_agent_failures import notify_agent_failure
from .message_delivery import MessageDelivery, SCHEDULED_PROMPT_LABEL, label_automatic_prompt
from .browser_wake import BrowserInboxWake
from .message_timeline import message_timeline, message_timeline_window
from .timeline_clock import preserve_timing, restore_timing, set_time, seconds
from .schedules import ScheduledPrompts
from .claude_code import ClaudeRPC
from .antigravity import AntigravityRPC
from .kimi import KimiRPC
from .kimi_history import PREFIX as KIMI_EXTERNAL_PREFIX, read_external as read_kimi_external
from .thread_inventory import external_kimi_threads
from .muse_code import MuseRPC
from .attention import AttentionClassifier
from . import application_context
from .thread_mentions import thread_mentions, provider_message
from .image_inputs import compact_command, message_images
from .navigation import NavigationStore, window_id
from .organization import OrganizationStore, app_agent_creators, describe_creators
from . import notification_policy
from .notification_policy import annotate_turn_origins
from .session_close import (archived_rollout_after_archive_timeout, archived_rollout_reported_missing,
                            is_external_codex_session, stop_terminal_session, verify_terminal_handoff)
from .session_defaults import session_defaults
from .workspaces import (
    matches_any_workspace,
    matches_workspace,
    thread_in_workspace,
    workspace_choices,
)
from .activity_api import activity_context, record_accepted
from .threads import CHANGE_ORIGIN
from .native_subagent_index import NativeSubagentIndex, spawns_subagent
from .provider_notices import NOTICE_TERMINATION, provider_notice, turn_notice
from .provider_transport import ProviderCommandRejected


class BrowserBusyError(CoordinationError):
    """A browser mutation conflicts with an active turn."""


class BrowserTurnChangedError(BrowserBusyError):
    """Steering was rejected before submitting input to the expected turn."""

    def __init__(self, message, *, attempted_turn_id=None):
        super().__init__(message)
        self.attempted_turn_id = attempted_turn_id


class BrowserNotSubmittedError(CoordinationError):
    """Input failed before crossing the provider submission boundary."""


def turn_pages_unsupported(error: CoordinationError) -> bool:
    """Whether this Codex build, or its store for this thread, cannot list turns in pages."""
    message = str(error)
    return ("unknown variant" in message or "Method not found" in message
            or "experimentalApi" in message or "is not supported" in message)


def before_first_message(error: CoordinationError) -> bool:
    """Whether Codex has not saved this conversation yet, so it has no turns to list."""
    return "is not materialized yet" in str(error) and "before first user message" in str(error)


def turn_pages(request, thread_id: str, *, limit: int, items: str):
    """Pages of a Codex conversation's turns, newest first."""
    cursor, seen = None, set()
    while True:
        page = request("thread/turns/list", {
            "threadId": thread_id, "limit": limit, "itemsView": items, "sortDirection": "desc",
            **({"cursor": cursor} if cursor else {})})
        if not isinstance(page, dict) or not isinstance(page.get("data"), list):
            raise CoordinationError("thread/turns/list is not supported by this Codex version.")
        for turn in page["data"]:
            if turn.get("metadata", "") is None:
                del turn["metadata"]  # Absent from a complete read; the saved turn stays equal.
        yield page["data"]
        cursor = page.get("nextCursor")
        if not cursor:
            return
        if cursor in seen:
            raise CoordinationError("Codex repeated a page of this conversation. Refresh before retrying.")
        seen.add(cursor)


class CodexRPC:
    """Multiplex requests, notifications, and approvals without blocking stdout."""

    def __init__(self, store: CoordinationStore, on_event: Callable, *, command=None):
        self.store = store
        self.on_event = on_event
        self.command = command or ["codex", "app-server"]
        self.process = None
        self.pending: dict[int | str, Future] = {}
        self.pending_methods = {}
        self.lock = threading.RLock()
        self.start_lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.next_id = 0
        self.readers: list[threading.Thread] = []
        self.errors: deque[str] = deque(maxlen=12)
        self.closed = False
        self.ready = False
        self.initialized_response = False
        self.channel = "codex:" + uuid.uuid4().hex

    def start(self) -> None:
        with self.start_lock:
            if self.closed:
                raise CoordinationError("Codex connection is closed. Restart the UI.")
            if self.ready:
                return
            if self.process is not None:
                projection = getattr(self.store, "provider_projection", None)
                if projection is not None and self.process.poll() is None:
                    if "initialize" in self.pending_methods.values():
                        deadline = time.monotonic() + 30
                        while not self.ready and time.monotonic() < deadline:
                            time.sleep(.02)
                        if not self.ready:
                            raise CoordinationError("Retained Codex initialization has not completed.")
                        return
                    if not self.initialized_response:
                        self.request("initialize", {"clientInfo": {
                            "name": "agent_coord_ui", "title": "Ribbon Field", "version": "0.1.0"
                        }}, start=False)
                    self.write({"method": "initialized", "params": {}})
                    self.ready = True
                    projection.checkpoint()
                    return
                if self.process.poll() is None:
                    raise CoordinationError("Codex app-server stopped. Restart the UI.")
                # Its output ended. Disconnect already unloaded its conversations,
                # so a replacement resumes each one on the next request.
                self._release_exited()
            env = dict(os.environ)
            for key in list(env):
                if key.startswith("ZELLIJ") or key in {
                    "AGENT_COORD_DELEGATION_ID", "AGENT_COORD_ZELLIJ_WAKE"
                }:
                    env.pop(key)
            env = client_environment(env, self.store.database_path, "codex")
            env["AGENT_COORD_APP_PROMPT"] = "1"
            projection = getattr(self.store, "provider_projection", None)
            if projection is not None:
                self.process = projection.open(self.channel, self.command, env, None, self._message, provider="codex")
                self.request("initialize", {"clientInfo": {
                    "name": "agent_coord_ui", "title": "Ribbon Field", "version": "0.1.0"
                }}, start=False)
                self.write({"method": "initialized", "params": {}})
                self.ready = True
                projection.checkpoint()
                return
            try:
                self.process = subprocess.Popen(
                    self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                    bufsize=1, env=env, start_new_session=True,
                )
            except OSError as exc:
                raise CoordinationError(f"Cannot start Codex: {exc}") from exc
            self.readers = [
                threading.Thread(target=self._read, daemon=True),
                threading.Thread(target=self._read_errors, daemon=True),
            ]
            for reader in self.readers:
                reader.start()
            try:
                self.request("initialize", {"clientInfo": {
                    "name": "agent_coord_ui", "title": "Ribbon Field", "version": "0.1.0"
                }}, start=False)
                self.write({"method": "initialized", "params": {}})
                self.ready = True
            except Exception:
                self.close()
                raise

    def _release_exited(self) -> None:
        """Release a provider whose output ended so start() can replace it."""
        projection = getattr(self.store, "provider_projection", None)
        if projection is not None:
            projection.close_exited_channel(self.channel)
        else:
            for reader in self.readers:
                if reader is not threading.current_thread():
                    reader.join(timeout=3)
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                stream.close()
        with self.lock:
            stale = list(self.pending.values())
            self.pending.clear()
            self.pending_methods.clear()
        for future in stale:
            if not future.done():
                future.set_exception(CoordinationError("Codex app-server disconnected."))
        self.process = None
        self.readers = []
        self.initialized_response = False
        self.channel = "codex:" + uuid.uuid4().hex

    def write(self, message: dict, *, answer_key=None) -> None:
        projection = getattr(self.store, "provider_projection", None)
        if projection is not None:
            projection.write(self.channel, message, answer_key=answer_key)
            return
        with self.write_lock:
            if self.closed or self.process is None or self.process.poll() is not None:
                raise CoordinationError("Codex app-server is unavailable. Restart the UI.")
            try:
                self.process.stdin.write(json.dumps(message) + "\n")
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise CoordinationError("Connection to Codex app-server was lost.") from exc

    def request(self, method: str, params: dict | None = None, *, start=True, timeout=30) -> Any:
        if start:
            self.start()
        future: Future = Future()
        projection = getattr(self.store, "provider_projection", None)
        request_id = None
        from .coordinator_projection import CODEX_QUERY_PREFIX, codex_query

        def register():
            nonlocal request_id
            with self.lock:
                if projection is not None and codex_query(method, params or {}):
                    request_id = CODEX_QUERY_PREFIX + uuid.uuid4().hex
                else:
                    self.next_id += 1
                    request_id = self.next_id
                    self.pending_methods[request_id] = method
                self.pending[request_id] = future
            return {"id": request_id, "method": method, "params": params or {}}
        try:
            # A concurrent checkpoint must not save a pending initialization
            # without the matching durable outbound command. Transport I/O
            # follows that transaction without holding the browser state lock.
            if projection is not None:
                projection.write_registered(self.channel, register)
                with self.store._writer.measure_request("provider.wait_response"):
                    return future.result(timeout=timeout)
            self.write(register())
            return future.result(timeout=timeout)
        except TimeoutError as exc:
            raise CoordinationError(f"Codex did not respond to {method}; refresh before retrying.") from exc
        finally:
            with self.lock:
                self.pending.pop(request_id, None)

    def _read_errors(self) -> None:
        for line in self.process.stderr:
            self.errors.append(line.rstrip()[-1000:])

    def _message(self, message):
        if "method" in message:
            if message["method"] == "bridge/disconnected":
                self.ready = False
                with self.lock:
                    pending = list(self.pending.values())
                def disconnected():
                    for future in pending:
                        if not future.done():
                            future.set_exception(CoordinationError("Codex app-server disconnected."))
                projection = getattr(self.store, "provider_projection", None)
                projection.after_commit(disconnected) if projection is not None else disconnected()
            self.on_event(message)
        else:
            with self.lock:
                future = self.pending.get(message.get("id"))
                method = self.pending_methods.pop(message.get("id"), None)
                if method == "initialize" and "error" not in message:
                    self.initialized_response = True
                    if future is None:
                        self.write({"method": "initialized", "params": {}})
                        self.ready = True
                if future and not future.done():
                    def complete():
                        if future.done():
                            return
                        if "error" in message:
                            future.set_exception(CoordinationError(str(message["error"].get("message", "Codex request failed."))))
                        else:
                            future.set_result(message.get("result"))
                    projection = getattr(self.store, "provider_projection", None)
                    projection.after_commit(complete) if projection is not None else complete()

    def _read(self) -> None:
        try:
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        continue
                    self._message(message)
                except (ValueError, KeyError, TypeError, CoordinationError, sqlite3.Error) as exc:
                    self.errors.append(str(exc)[-1000:])
        finally:
            self.ready = False
            with self.lock:
                for future in self.pending.values():
                    if not future.done():
                        future.set_exception(CoordinationError("Codex app-server disconnected."))
            try:
                self.on_event({"method": "bridge/disconnected", "params": {}})
            except sqlite3.Error as exc:
                self.errors.append(str(exc)[-1000:])

    def close(self) -> None:
        self.closed = True
        self.ready = False
        if self.process is None:
            return
        projection = getattr(self.store, "provider_projection", None)
        if projection is not None:
            projection.close_channel(self.channel)
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)
        for reader in self.readers:
            if reader is not threading.current_thread():
                reader.join(timeout=3)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()


# Provider events that change one open conversation, not the thread list.
CONVERSATION_ONLY_EVENTS = frozenset({"thread/usage/updated", "thread/tokenUsage/updated", "turn/diff/updated",
                                      "turn/plan/updated", "account/rateLimits/updated", "deprecationNotice",
                                      "mcpServer/startupStatus/updated", "warning", "turn/wait/updated", "turn/retry"})
INVENTORY_REUSE_SECONDS = 1.0
# The provider transport discards a reply above 64 MiB, and a complete long
# conversation exceeds that. One turn has reached 19 MB, so request few at a time.
HISTORY_PAGE_TURNS = 5
HISTORY_INDEX_TURNS = 100  # Without items, about 270 bytes a turn. Codex allows no more.
TERMINAL_TURNS = frozenset({"completed", "failed", "interrupted"})
# Composer commands that change or report saved session settings only. They
# take the same path as the session pickers, without loading the provider thread.
SETTINGS_COMMANDS = frozenset({"/model", "/effort", "/permissions", "/yolo", "/fast", "/ultrafast", "/utrafast", "/help"})
RESIDENCY_INTERVAL_SECONDS = 60.0
# One synchronization announces at most this many changed families; the inventory covers the rest.
NATIVE_SUBAGENT_ANNOUNCEMENTS = 20


def turn_bound_command(message) -> bool:
    """Whether ``message`` is a runtime command that changes the conversation.

    Such a command cannot run inside a turn: native compaction, and settings or
    directory changes, which apply from the next turn. Submitted during a turn,
    it waits in the queue rather than reaching the model as steering text.
    Reports (/help, /model, /cd and /fast status without a change) run at once.
    """
    if compact_command(message):
        return True
    parts = message.split() if isinstance(message, str) else []
    command = parts[0].lower() if parts else ""
    if command == "/yolo":
        return True
    if command in {"/fast", "/ultrafast", "/utrafast"}:
        return len(parts) == 1 or parts[1].lower() != "status"
    return command in {"/cd", "/model", "/effort", "/permissions"} and len(parts) > 1


# Streamed deltas are usually a few kilobytes; one large event triggers a
# recount, and the oldest events leave the ring until it fits the budget.
LARGE_EVENT_CHARACTERS = 16 * 1024
EVENT_REPLAY_CHARACTERS = 32 * 1024 * 1024


def event_characters(event: dict) -> int:
    """Approximate characters of an event's text payload, without serializing it."""
    params = event.get("params")
    if not isinstance(params, dict):
        return 256
    size = 256
    delta = params.get("delta")
    if isinstance(delta, str):
        size += len(delta)
    for container in (params.get("item"), params.get("turn")):
        if isinstance(container, dict):
            for value in container.values():
                if isinstance(value, str):
                    size += len(value)
            for item in container.get("items") or () if isinstance(container.get("items"), list) else ():
                if isinstance(item, dict):
                    size += sum(len(value) for value in item.values() if isinstance(value, str))
    return size


def _recovery_terms(record: dict) -> tuple[int, str | None, str | None] | None:
    """(characters, SHA-256, revision) by which an unpublished output may be recovered: the
    digest of a complete value or of a stream received whole, else the revision streamed."""
    characters = record.get("characters")
    expected = record.get("contentSha256") or record.get(RECEIVED_DIGEST_FIELD)
    revision = record.get(REVISION_FIELD)
    expected = expected if isinstance(expected, str) else None
    revision = revision if isinstance(revision, str) else None
    if not isinstance(characters, int) or (expected is None and revision is None):
        return None
    return characters, expected, revision


class BrowserSessions:
    def __init__(self, store: CoordinationStore, cwd: str | None = None, *, rpc_factory=CodexRPC, claude_factory=ClaudeRPC, antigravity_factory=AntigravityRPC, kimi_factory=KimiRPC, muse_factory=MuseRPC):
        self.store = store
        self.retain_transport_on_close = False
        self.cwd = str(Path(cwd).expanduser().resolve()) if cwd else None
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.events_changed = threading.Condition()
        self.events: deque[dict] = deque(maxlen=1500)
        self.sequence = 0
        self._inflight_sequences: set[int] = set()
        self.turn_revisions: dict[str, int] = {}
        self.requests: dict[str, dict] = {}
        # Local submissions survive an event rollback but never transfer to a new runtime.
        self._answers_in_flight: set[str] = set()
        self.active: dict[str, str | None] = {}
        self.loaded: set[str] = set()
        self.loaded_clients: dict[str, str] = {}
        self.thread_locks: dict[str, threading.RLock] = {}
        self.starting_notification_context: dict[str, dict] = {}
        self.histories: dict[str, dict] = {}
        # thread_id -> (turn_id, item_id) -> accumulator for streaming command output.
        self.output_accumulators: dict[str, dict[tuple[str, str], OutputAccumulator]] = {}
        # Output file I/O deferred until the session lock is released.
        self.output_io_lock = threading.Lock()
        self.due_output_writers: list = []
        self.pending_output_files: list = []
        # id(writer) -> pending entry, for finished writers a caller is publishing now.
        self.publishing_output_files: dict[int, tuple] = {}
        # Writers of outputs resumed without their beginning, kept as evidence outside the lock.
        self.evidence_output_writers: list = []
        # Per applying thread: complete outputs the next frame's journal entry keeps as evidence
        # (see journal_frame_evidence).
        self.frame_evidence = threading.local()
        # (device, inode, size, mtime) -> SHA-256 of output files already verified for download.
        self.verified_outputs: dict[tuple, str] = {}
        # Committed saves settle the live journal (see TranscriptStore.settle_live).
        store.transcripts.live_saved = self.settle_live_journal
        store.transcripts.live_failed = self.journal_failed
        store.transcripts.outputs_recovered = self.record_recovered_outputs
        self.dirty_histories: set[str] = set()
        self.history_revisions: dict[str, int] = {}
        self.saved_history_windows = SavedHistoryWindows()
        self.usage_recovery_attempts: set[str] = set()
        self.persistence = BrowserPersistence(context=self._persistence_context)
        # A runtime handover shares one monotonic budget with its supervisor.
        self.shutdown_deadline = None
        self.shutdown_report = None
        self.history_persistence = HistoryPersistence(store, on_saved=self._seed_history_search)
        self.conversation_barrier = lambda identity: self.persistence.flush(key=identity)
        self.store.conversation_barrier = self.conversation_barrier
        self.history_lock = threading.Lock()
        self.external_history_reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="external-history")
        self.native_subagents = NativeSubagentIndex(store, changed=self._native_subagents_changed)
        self.desktop_project_windows: dict[str, dict] = {}
        self.desktop_project_revision = 0
        self.inventory_lock = threading.Lock()
        self.inventory_generation = 0
        self.inventory_builds: dict[bool, Future] = {}
        self.creators_cache = None
        from .family_snapshot import FamilySnapshotCache
        self.family_cache = FamilySnapshotCache(store, self.allows_workspace)
        from .conversation_open_validator import ConversationOpenValidator
        self.open_validator = ConversationOpenValidator(self)
        self.last_used: dict[str, float] = {}
        self.released_subagents: set[str] = set()  # Unsubscribed; Codex closes them after its grace period.
        self.residency_stopped = threading.Event()
        self.residency_worker = None
        self.database_checkpoint = None
        self.search_index_worker = None
        self.history_rpc = None
        self.rpc_factory = rpc_factory
        self.permission_catalogs = {}
        self.permission_effective = {}
        self.extra_workspaces: set[str] = set()
        self.model_catalogs: dict[str, list[dict]] = {}
        from .execution_state import RuntimeExecution
        self.execution = RuntimeExecution(self)
        self.closed = False
        self.activity = store.threads.activity
        with store._connection() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS browser_sessions (
                thread_id TEXT PRIMARY KEY, cwd TEXT NOT NULL, name TEXT NOT NULL,
                model TEXT, effort TEXT, created_at REAL NOT NULL,
                updated_at REAL NOT NULL, archived INTEGER NOT NULL DEFAULT 0
            )""")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(browser_sessions)")}
            if "client" not in columns:
                connection.execute("ALTER TABLE browser_sessions ADD COLUMN client TEXT NOT NULL DEFAULT 'codex'")
            if "yolo" not in columns:
                connection.execute("ALTER TABLE browser_sessions ADD COLUMN yolo INTEGER NOT NULL DEFAULT 0")
            if "permission_mode" not in columns:
                connection.execute("ALTER TABLE browser_sessions ADD COLUMN permission_mode TEXT")
            if "service_tier" not in columns:
                connection.execute("ALTER TABLE browser_sessions ADD COLUMN service_tier TEXT")
            instruction_bindings.ensure_schema(connection)
            ensure_history_schema(connection)
            from .thread_search import ContextIndex
            store.search_context = ContextIndex(connection)
        migrate_if_needed(store)
        self.navigation = NavigationStore(store)
        from .submission_receipts import SubmissionReceipts
        self.submissions = SubmissionReceipts(store)
        self.queue = BrowserMessageQueue(self)
        self.rpc = rpc_factory(store, self._event)
        self.claude = claude_factory(store, self._event)
        self.antigravity = antigravity_factory(store, self._event)
        self.kimi = kimi_factory(store, self._event)
        self.muse = muse_factory(store, self._event)
        # Upgrade incomplete legacy rows only. Rebuilding every complete thread
        # projection here makes coordinator readiness scale with all saved chats.
        threads = self.store.threads
        with self.store.reading(), self.store._connection() as connection:
            previous = connection.execute("""SELECT b.*, t.thread_id AS existing_work_thread,
                s.session_id IS NOT NULL AS registered
                FROM browser_sessions b LEFT JOIN work_threads t ON t.thread_id = b.thread_id
                LEFT JOIN sessions s ON s.session_id = b.thread_id
                WHERE t.thread_id IS NULL OR t.project_cwd IS NULL OR t.original_request = ''
                   OR (s.bead_id IS NOT NULL AND s.bead_id != '' AND NOT EXISTS (
                       SELECT 1 FROM thread_links l WHERE l.thread_id = b.thread_id
                       AND l.kind = 'bead' AND l.target = s.bead_id
                       AND l.project_id = t.project_id AND l.label = s.bead_id))""").fetchall()
        for row in previous:
            if not row["registered"]:
                # A creation interrupted before its session was registered
                # (for example by a locked database) cannot be opened. It
                # must not prevent the runtime, and every agent, from starting.
                logging.getLogger(__name__).warning("Skipping unregistered browser session %s", row["thread_id"])
                continue
            thread = threads.ensure(row["thread_id"])
            # A routed message can reopen UI placement while the provider is
            # still archived. Only migrate placement for a newly created row.
            if row["archived"] and row["existing_work_thread"] is None:
                threads.update(row["thread_id"], attention="archived")
            if not thread["original_request"]:
                history = self._history(row["thread_id"])
                first = next((item for turn in history.get("turns", []) for item in turn.get("items", []) if item.get("type") == "userMessage"), None)
                if first:
                    self.store.threads.capture_request(row["thread_id"], "\n".join(c.get("text", "") for c in first.get("content", [])))
        self.classifier = AttentionClassifier(self)
        self.schedules = ScheduledPrompts(self)
        self.message_delivery = MessageDelivery(self.store)
        self.delivery_inflight = {}
        # thread_id -> provider turn id (None while starting) of an automatic compaction.
        self.auto_compactions = {}
        # The last finished automatic compaction turn per thread. A busy database
        # retries a whole persistence step, so finishing must answer the same way twice.
        self.finished_auto_compactions = {}
        # Threads held active (with no turn) by a native compaction that ends with a
        # compaction item instead of a turn (Muse). The provider reports its end.
        self.provider_compactions = set()
        if hasattr(self.muse, "compaction_settled"):
            self.muse.compaction_settled = self._provider_compaction_settled
        self.inbox_wake = BrowserInboxWake(self)
        from .event_subscriptions import EventSubscriptions
        self.event_subscriptions = EventSubscriptions(store, cwd=self.cwd)
        from .sidecars import SidecarRuntime
        self.sidecars = SidecarRuntime(self)
        from .reviews import ReviewRuntime
        self.reviews = ReviewRuntime(self)
        from .dispatch_runtime import DispatchRuntime
        self.dispatch = DispatchRuntime(self)
        from .turn_watchdog import TurnWatchdog
        self.watchdog = TurnWatchdog(self)
        from .session_control import SessionControl
        self.session_control = SessionControl(store)
        from .public_output import PublicOutput
        self.public_output = PublicOutput(self)
        from .desktop_runtime import install_session_admission
        install_session_admission(self)
        from .external_work import ExternalWorkRuntime
        self.external_work = ExternalWorkRuntime(self)
        if getattr(store, "provider_transport", None) is not None:
            from .coordinator_projection import CoordinatorProjection
            self.projection = store.provider_projection = CoordinatorProjection(self, store.provider_transport)
            self.projection.load()

    @contextmanager
    def _persistence_context(self):
        if self.persistence.closing:
            # The shutdown drain is the handover's critical path. A background
            # entry with a short deadline starves behind sustained foreground
            # writers and loses its queue position on every retry.
            with self.store.connection_timeout(1000), self.store.database_operation("persistence.drain"):
                yield
            return
        # A zero admission timeout continually forfeits the writer queue's
        # fairness under foreground traffic. Keep this wait finite, while
        # allowing accepted background work to take its scheduled turn.
        with self.store.connection_timeout(100), self.store.database_operation("persistence", priority="background"):
            yield

    def _writer_diagnostics(self):
        """Content-free writer contention evidence for a bookkeeping drain."""
        metrics = self.store.database_metrics()
        evidence = {key: metrics[key] for key in ("active_operation", "active_duration_ms", "queue_depth",
                                                  "maximum_queue_depth", "admission_timeouts")}
        evidence["recent_admission_timeouts"] = metrics["admission_timeout_records"][-4:]
        evidence["recent_slow_writer_scopes"] = [
            {key: scope.get(key) for key in ("operation", "duration_ms", "off_cpu_ms")}
            for scope in metrics["slow_writer_scopes"][-4:]]
        return evidence

    def _thread_lock(self, thread_id: str):
        with self.lock:
            return self.thread_locks.setdefault(thread_id, threading.RLock())

    def allow_workspace(self, path: str) -> None:
        """Allow cross-repo access to an explicitly registered repository root."""
        resolved = str(Path(path).expanduser().resolve())
        with self.lock:
            extras = getattr(self, "extra_workspaces", None)
            if extras is None:
                extras = self.extra_workspaces = set()
            extras.add(resolved)
            ws_cache = getattr(self, "_verified_workspaces", None)
            if ws_cache is not None:
                ws_cache.clear()
        self.inventory_changed()

    def allows_workspace(self, cwd: str) -> bool:
        return matches_any_workspace(cwd, self.cwd, getattr(self, "extra_workspaces", ()))

    def allows_thread(self, thread_id: str, *, cwd: str | None = None, project_cwd: str | None = None) -> bool:
        return thread_in_workspace(
            self.store,
            thread_id,
            self.cwd,
            cwd=cwd,
            project_cwd=project_cwd,
            extra_workspaces=getattr(self, "extra_workspaces", ()),
        )

    def _message_timeline(self, thread_id: str, thread_cwd: str) -> list[dict]:
        return message_timeline(
            self.store,
            thread_id,
            self.cwd if matches_workspace(thread_cwd, self.cwd) else None,
        )

    def _record_from_row(self, thread_id: str, row) -> dict:
        if row is None:
            raise CoordinationError("Browser session not found in this workspace.")
        ws_cache = getattr(self, "_verified_workspaces", None)
        if ws_cache is None:
            ws_cache = self._verified_workspaces = set()
        ws_key = (row["cwd"], self.cwd, tuple(sorted(getattr(self, "extra_workspaces", ()))))
        if ws_key not in ws_cache:
            if self.allows_workspace(row["cwd"]):
                ws_cache.add(ws_key)
            elif not self.allows_thread(thread_id, cwd=row["cwd"]):
                raise CoordinationError("Browser session not found in this workspace.")
        record = dict(row)
        record["permission_mode"] = selected_mode(record)
        cached = self.permission_catalogs.get((record["client"], record["cwd"]))
        if cached is not None:
            record.update(selection(record["permission_mode"], cached))
        elif record["client"] == "claude":
            record.update(selection(record["permission_mode"], CLAUDE_MODES))
        provider = self._provider(record["client"])
        if hasattr(provider, "supports_compaction"):
            record["supports_compaction"] = provider.supports_compaction(thread_id)
        state = getattr(provider, "permission_state", None)
        record["permission_mode_effective"] = (self.permission_effective.get(thread_id) if record["client"] == "codex"
                                               else state(thread_id) if state else None)
        record["instruction_binding"] = self._binding_summary(thread_id, record.get("instruction_revision"))
        return record

    def _binding_summary(self, thread_id, revision):
        """Safe binding metadata; unbound rows need no further read."""
        if not revision:
            return None
        return instruction_bindings.summary(instruction_bindings.load(self.store, thread_id))

    def _record(self, thread_id: str) -> dict:
        with self.store.reading(), self.store._connection() as connection:
            row = connection.execute(
                "SELECT * FROM browser_sessions WHERE thread_id = ?", (thread_id,)
            ).fetchone()
        return self._record_from_row(thread_id, row)

    def permission_modes(self, client: str = "codex", cwd: str | None = None) -> list[dict]:
        provider = self._provider(client)
        cwd = str(Path(cwd or self.cwd or os.getcwd()).expanduser().resolve())
        if not Path(cwd).is_dir() or not self.allows_workspace(cwd):
            raise CoordinationError("Choose an existing directory within this UI's workspace.")
        key = (client, cwd)
        with self.lock:
            cached = self.permission_catalogs.get(key)
        if cached is None:
            catalog = codex_modes(provider, cwd) if client == "codex" else provider.permission_modes(cwd)
            with self.lock:
                self.permission_catalogs[key] = catalog
            cached = catalog
        return [dict(entry) for entry in cached]

    def permission_selection(self, client="codex", *, cwd=None, yolo=False, permission_mode=None):
        if not isinstance(yolo, bool):
            raise CoordinationError("YOLO must be true or false.")
        mode = permission_mode or legacy_mode(client, yolo)
        return selection(mode, self.permission_modes(client, cwd))

    def _permission_options(self, record, *, turn=False):
        client = record.get("client", "codex")
        mode = selected_mode(record)
        if client == "codex":
            return codex_options(mode, [record["cwd"], str(self.store.database_path.parent)], turn=turn)
        return {"permissionMode": mode,
                "approvalPolicy": "never" if is_legacy_yolo(client, mode) else "on-request"}

    def _provider(self, client: str):
        if not isinstance(client, str) or client not in {"codex", "claude", "antigravity", "kimi", "muse"}:
            raise CoordinationError("Choose Codex, Claude Code, Google Antigravity, Kimi Code, or Muse Code as the session provider.")
        return {"codex": self.rpc, "claude": self.claude, "antigravity": self.antigravity, "kimi": self.kimi, "muse": self.muse}[client]

    def _rpc(self, thread_id: str):
        # Saved terminal Codex threads can be read before browser adoption/fork.
        with self.store.reading(), self.store._connection() as db:
            session = db.execute("SELECT cwd, client FROM sessions WHERE session_id=?", (thread_id,)).fetchone()
        if session is None:
            raise CoordinationError(f"Session {thread_id} is not registered.")
        if not self.allows_thread(thread_id, cwd=session["cwd"]):
            raise CoordinationError("Session not found in this workspace.")
        return self._provider(session["client"])

    def _publish(self, method: str, params: dict, **extra) -> None:
        is_stream_only = not extra.get("requestKey") and (
            method.startswith(("item/", "hook/"))
            or method.endswith(("/delta", "/outputDelta"))
            or method in CONVERSATION_ONLY_EVENTS
        )
        if not is_stream_only:
            self.inventory_changed()
        projection = getattr(self, "projection", None)
        if projection is not None and projection.buffer_publication({"method": method, "params": params, **extra}):
            return
        with self.events_changed:
            self.sequence += 1
            event = {"seq": self.sequence, "method": method, "params": params, **extra}
            self.events.append(event)
            self._limit_event_replay_locked((event,))
            if hasattr(self, "public_output"):
                self.public_output.observe((event,))
            self.events_changed.notify_all()
        with self.changed:
            self.changed.notify_all()
        if projection is not None and not is_stream_only:
            projection.publication(event)

    def publish_batch(self, raw_events: list[dict]) -> list[dict]:
        """Atomically allocate monotonic sequence numbers and publish a streaming batch."""
        if not raw_events:
            return []
        assigned: list[dict] = []
        with self.events_changed:
            for raw in raw_events:
                self.sequence += 1
                assigned.append({"seq": self.sequence, **raw})
            self.events.extend(assigned)
            self._limit_event_replay_locked(assigned)
            if hasattr(self, "public_output"):
                self.public_output.observe(assigned)
            self.events_changed.notify_all()
        with self.changed:
            self.changed.notify_all()
        return assigned

    def _limit_event_replay_locked(self, added) -> None:
        """Keep the replay ring within a character budget; a client behind it is reset."""
        if not any(event_characters(event) > LARGE_EVENT_CHARACTERS for event in added):
            return
        total = sum(event_characters(event) for event in self.events)
        while len(self.events) > 1 and total > EVENT_REPLAY_CHARACTERS:
            total -= event_characters(self.events.popleft())

    def reserve_event_sequences(self, raw_events: list[dict]) -> list[dict]:
        """Reserve monotonic sequence numbers before durable commit; holdSSE frontier until committed."""
        if not raw_events:
            return []
        reserved: list[dict] = []
        with self.events_changed:
            for raw in raw_events:
                self.sequence += 1
                self._inflight_sequences.add(self.sequence)
                reserved.append({"seq": self.sequence, **raw})
        return reserved

    def commit_reserved_events(self, events: list[dict]) -> None:
        """Publish durably committed events in strict sequence order and advance SSE frontier."""
        if not events:
            return
        with self.events_changed:
            for ev in events:
                self._inflight_sequences.discard(ev["seq"])
            if not self.events or events[0]["seq"] > self.events[-1]["seq"]:
                self.events.extend(events)
            else:
                merged = sorted([*self.events, *events], key=lambda item: item["seq"])
                self.events = deque(merged[-1500:], maxlen=1500)
            if events[-1]["seq"] > self.sequence:
                self.sequence = events[-1]["seq"]
            self._limit_event_replay_locked(events)
            if hasattr(self, "public_output"):
                self.public_output.observe(events)
            self.events_changed.notify_all()
        with self.changed:
            self.changed.notify_all()

    def abort_reserved_events(self, events: list[dict]) -> None:
        """Release reserved sequence numbers on transaction rollback."""
        if not events:
            return
        with self.events_changed:
            seqs = {ev["seq"] for ev in events}
            self._inflight_sequences -= seqs
            highest_committed = self.events[-1]["seq"] if self.events else 0
            highest_inflight = max(self._inflight_sequences, default=0)
            if max(seqs) == self.sequence and max(highest_committed, highest_inflight) < min(seqs):
                self.sequence = min(seqs) - 1
            self.events_changed.notify_all()

    def append_committed_events(self, events):
        """Publish under the session lock only after the corresponding storage commit."""
        if not events:
            return
        with self.events_changed:
            if not self.events or events[0]["seq"] > self.events[-1]["seq"]:
                self.events.extend(events)
            else:
                merged = sorted([*self.events, *events], key=lambda item: item["seq"])
                self.events = deque(merged[-1500:], maxlen=1500)
            if events[-1]["seq"] > self.sequence:
                self.sequence = events[-1]["seq"]
            self._limit_event_replay_locked(events)
            if hasattr(self, "public_output"):
                self.public_output.observe(events)
            self.events_changed.notify_all()
        with self.changed:
            self.changed.notify_all()

    def inventory_changed(self) -> None:
        with self.inventory_lock:
            self.inventory_generation += 1

    def _durably_busy(self, thread_ids) -> set[str]:
        """Loaded conversations whose saved state says work is under way or due."""
        # Releasing a Claude process ends its session (SessionEnd hook), which
        # fails an active delegation of that child. A declared write scope marks
        # an assignment in progress whose protection must not lapse. It has
        # lapsed once the session is stale, because conflict checks then ignore
        # it (_live_rows). Agents often finish without clearing their scope, so
        # a lapsed one must not keep the process. The next turn renews it.
        conditions = ["EXISTS (SELECT 1 FROM sessions s WHERE s.session_id = t.value AND (s.turn_active = 1 "
                      "OR (s.write_scope_json IS NOT NULL AND s.write_scope_json NOT IN ('', '[]') "
                      "AND s.last_seen_at >= ?)))"]
        with self.store.reading(), self.store._connection() as db:
            if has_table(db, "delegations"):
                conditions.append("EXISTS (SELECT 1 FROM delegations d WHERE d.child_session_id = t.value "
                                  "AND d.status IN ('launching', 'launched', 'attached'))")
            if has_table(db, "browser_message_queue"):
                conditions.append("EXISTS (SELECT 1 FROM browser_message_queue q WHERE q.thread_id = t.value AND q.state = 'queued')")
            if has_table(db, "message_wake_attempts"):
                conditions.append("EXISTS (SELECT 1 FROM message_wake_attempts a WHERE a.session_id = t.value AND a.outcome = 'claimed')")
            waking = ("NOT EXISTS (SELECT 1 FROM browser_inbox_wake w WHERE w.thread_id = t.value AND w.paused = 1)"
                      if has_table(db, "browser_inbox_wake") else "1")
            # The inbox wake never claims a message again after a wake or delivery
            # attempt. One left undelivered waits for the next turn, not for a process.
            untried = "".join(f" AND NOT EXISTS (SELECT 1 FROM {table} a WHERE a.message_id = m.id)"
                              for table in ("message_wake_attempts", "message_delivery_attempts") if has_table(db, table))
            conditions.append("EXISTS (SELECT 1 FROM messages m WHERE m.recipient_session_id = t.value "
                              "AND m.delivered_at IS NULL AND m.classification = 'action_required' "
                              "AND m.suppressed_at IS NULL AND " + waking + untried + ")")
            if has_table(db, "review_runs"):
                conditions.append("EXISTS (SELECT 1 FROM review_runs r WHERE (r.owner_id = t.value OR r.critic_id = t.value) "
                                  "AND r.state IN ('active', 'creating'))")
            return {row[0] for row in db.execute("SELECT t.value FROM json_each(?) t WHERE " + " OR ".join(conditions),
                                                 (json.dumps(list(thread_ids)),
                                                  self.store.clock() - self.store.stale_after_seconds))}

    def release_idle_conversations(self, now=None) -> list[str]:
        """Release provider resources of idle loaded conversations beyond the warm set.

        Running turns, live Claude background tasks, pending input, unsaved
        history, queued or due inbox work and active reviews keep a
        conversation loaded (conversation_residency).
        """
        now = time.monotonic() if now is None else now
        with self.lock:
            loaded = sorted(self.loaded)
            for thread_id in loaded:
                self.last_used.setdefault(thread_id, now)
            busy = {thread_id for thread_id in loaded if thread_id in self.active or thread_id in self.dirty_histories}
            clients = {thread_id: self.loaded_clients.get(thread_id) for thread_id in loaded}
            busy.update(request["params"].get("threadId") for request in self.requests.values())
            used = {thread_id: self.last_used[thread_id] for thread_id in loaded}
        if not loaded:
            return []
        busy.update(thread_id for thread_id in loaded
                    if clients[thread_id] == "claude" and self.claude.background_active(thread_id))
        busy |= self._durably_busy(loaded)
        candidates = releasable([Resident(thread_id, used[thread_id], thread_id in busy) for thread_id in loaded], now)
        return [thread_id for thread_id in candidates if self._release(thread_id, used[thread_id])]

    def _release(self, thread_id: str, selected_use: float) -> bool:
        lock = self._thread_lock(thread_id)
        if not lock.acquire(blocking=False):
            return False  # A send, open or stop is using it; the next sweep retries.
        try:
            # Selection read state without this lock. Recheck under it: the
            # conversation may have been opened or given work since. Sends,
            # wakes and queue dispatch take this lock, and a conversation
            # released anyway resumes on its next use.
            with self.lock:
                client = self.loaded_clients.get(thread_id)
                if (thread_id not in self.loaded or thread_id in self.active or thread_id in self.dirty_histories
                        or self.last_used.get(thread_id) != selected_use
                        or any(request["params"].get("threadId") == thread_id for request in self.requests.values())):
                    return False
            if self._durably_busy([thread_id]):
                return False
            provider = self._provider(client or self._record(thread_id)["client"])
            if hasattr(provider, "release"):
                if provider.release(thread_id) is False:
                    return False
            elif client == "codex":
                # Codex closes an unsubscribed idle thread and its MCP servers
                # after a grace period (1 minute for 0.177.4 in an
                # isolated probe); see docs/responsiveness.md.
                provider.request("thread/unsubscribe", {"threadId": thread_id})
            with self.lock:
                self.loaded.discard(thread_id)
                self.loaded_clients.pop(thread_id, None)
                self.last_used.pop(thread_id, None)
                self.histories.pop(thread_id, None)
                self.history_persistence.forget(thread_id)
            # Shown as saved, as after a runtime restart; opening resumes it.
            self.store.end_session(thread_id)
            self._publish("browser/changed", {"threadId": thread_id})
            return True
        except Exception:
            logging.getLogger(__name__).exception("Could not release idle conversation %s", thread_id)
            return False
        finally:
            lock.release()

    def _loaded_codex_threads(self, identities) -> list[dict]:
        """Read current provider status when deciding whether a family can be released."""
        threads = []
        for identity in identities:
            try:
                threads.append(self.rpc.request("thread/read", {"threadId": identity, "includeTurns": False})["thread"])
            except CoordinationError:
                continue  # Closed since it was listed.
        return threads

    def release_finished_subagents(self) -> list[str]:
        """Unsubscribe from the finished subagents of Codex conversations already released.

        Codex subscribes this client to each subagent it starts and closes only
        unsubscribed threads. Releasing the root alone therefore kept every
        subagent, with its history and MCP servers, until the app-server stopped.
        """
        if not getattr(self.rpc, "ready", True):
            return []  # Not started: nothing is loaded, and a sweep must not start it.
        listed = self.rpc.request("thread/loaded/list", {}).get("data") or []
        with self.lock:
            self.released_subagents.intersection_update(listed)
            unexamined = set(listed) - self.released_subagents - self.loaded
        if not unexamined:
            return []
        released = []
        for root, members in released_families(self._loaded_codex_threads(listed), self.loaded).items():
            lock = self._thread_lock(root)
            if not lock.acquire(blocking=False):
                continue  # The root is being resumed; the next sweep decides again.
            try:
                # Resuming takes this lock. Without its root or a working member, an
                # idle family gets no work, so the members read again here stay idle.
                current = self._loaded_codex_threads(members)
                for identity in released_families(current, self.loaded).get(root, []):
                    if identity not in self.released_subagents:
                        self.rpc.request("thread/unsubscribe", {"threadId": identity})
                        with self.lock:
                            self.released_subagents.add(identity)
                        released.append(identity)
            finally:
                lock.release()
        return released

    def _codex_family_metadata(self, identities):
        """Only ancestry is needed here. Fall back for older or unindexed threads."""
        for offset in range(0, len(identities), 100):
            batch = identities[offset:offset + 100]
            found = {}
            if len(batch) > 1:
                try:
                    page = self.rpc.request("thread/list", {
                        "includedThreadIds": batch, "limit": len(batch),
                        "sourceKinds": ["subAgentThreadSpawn", "subAgent", "appServer", "cli", "vscode"],
                    })
                    found = {row["id"]: row for row in page.get("data") or []
                             if row.get("id") in batch and row.get("sessionId") and "parentThreadId" in row}
                except CoordinationError:
                    pass
            missing = [tid for tid in batch if tid not in found]
            found.update((row["id"], row) for row in self._loaded_codex_threads(missing))
            for tid in batch:
                if tid in found:
                    yield found[tid]

    def _restore_subagents(self, root: str) -> None:
        """Subscribe again to a resumed conversation's subagents that Codex still holds.

        Codex keeps an unsubscribed thread for a while. If its root gives it more
        work then, its events and approval requests would reach no client. The
        app-server is asked, because it can outlive the runtime that released them.
        """
        try:
            listed = self.rpc.request("thread/loaded/list", {}).get("data") or []
            # Browser conversations already have subscriptions. An unknown
            # child can survive a coordinator restart, so check it even when
            # our record of released children is empty.
            with self.lock:
                candidates = [tid for tid in listed if tid != root and tid not in self.loaded]
            for thread in self._codex_family_metadata(candidates):
                if thread.get("sessionId") == root and thread.get("parentThreadId") and thread["id"] != root:
                    self.rpc.request("thread/resume", {"threadId": thread["id"], "excludeTurns": True})
                    with self.lock:
                        self.released_subagents.discard(thread["id"])
        except Exception:
            logging.getLogger(__name__).warning("Could not follow the subagents of %s again", root, exc_info=True)

    def prewarm(self, thread_id: str) -> dict:
        """Start an idle conversation's provider process while its user composes.

        Opening a conversation stays offline; entering the composer signals the
        next message, which then need not wait for the provider to start (Claude
        Code with its plugins and MCP servers, or agy acp resuming its session).
        Providers with one shared process (Codex) have nothing to start.
        """
        record = self._record(thread_id)
        provider = self._provider(record["client"])
        with self.lock:
            started = (callable(getattr(provider, "prewarm", None)) and thread_id not in self.active
                       and not record["archived"])
            if started:
                self.last_used[thread_id] = time.monotonic()
        if started:
            threading.Thread(target=self._prewarm, args=(thread_id,), name=record["client"] + "-prewarm", daemon=True).start()
        return {"started": started}

    def _prewarm(self, thread_id: str) -> None:
        try:
            record = self._record(thread_id)
            if thread_id not in self.loaded:
                with self._thread_lock(thread_id):
                    self._resume_thread(thread_id, record)
            self._provider(record["client"]).prewarm(thread_id)
        except Exception:
            logging.getLogger(__name__).warning("Provider prewarm failed for %s", thread_id, exc_info=True)

    def start_residency(self) -> None:
        if self.residency_worker is None:
            self.residency_worker = threading.Thread(target=self._run_residency, name="conversation-residency", daemon=True)
            self.residency_worker.start()

    def start_database_checkpoint(self) -> None:
        from .desktop_runtime import _OWNED_DATABASES
        from .database_checkpoint import DatabaseCheckpoint
        if (not self.closed and not self.store.read_only and self.database_checkpoint is None
                and str(self.store.database_path) in _OWNED_DATABASES):
            self.database_checkpoint = DatabaseCheckpoint(self.store.database_path)
            self.database_checkpoint.start()

    def start_search_index(self) -> bool:
        """Schedule derived indexing after runtime checkpoint maintenance starts."""
        from .desktop_runtime import _OWNED_DATABASES
        with self.lock:
            if (self.closed or self.store.read_only or self.search_index_worker is not None
                    or str(self.store.database_path) not in _OWNED_DATABASES):
                return False
            self.search_index_worker = threading.Thread(target=self._prepare_search, name="search-prepare", daemon=True)
            self.search_index_worker.start()
            return True

    def _prepare_search(self) -> None:
        from .thread_search import prepare_search
        try:
            with self.store._writer.measure_request("search.prepare"):
                self.store.search_store._ensure_initialized()
                if not self.closed:
                    prepare_search(self.store, lambda: self.closed)
        except Exception:
            logging.getLogger(__name__).exception("Background search preparation failed")

    def _run_residency(self) -> None:
        while not self.residency_stopped.wait(RESIDENCY_INTERVAL_SECONDS):
            if self.closed:
                return
            try:
                self.execution.heartbeat()
                self.release_idle_conversations()
                self.release_finished_subagents()
                with self.admission.enter() as admitted:
                    if admitted:
                        self.claude.report_lost_background_work()
                self.native_subagents.synchronize()
                if self.database_checkpoint is not None:
                    with self.admission.enter() as admitted:
                        if admitted:
                            self.store.transcripts.maintain_transcripts()
            except Exception:
                logging.getLogger(__name__).exception("Idle conversation release failed")

    def work_thread_inventory(self, *, archived=False) -> bytes:
        return self.work_thread_inventory_response(archived=archived)[0]

    def work_thread_inventory_response(self, *, archived=False) -> tuple[bytes, str]:
        """Return the encoded thread list and its entity tag, shared by concurrent readers.

        Every window, pane, paired phone and event burst asks for the whole
        list; separate builds convoyed on the GIL behind each other and behind
        user requests. One build now serves every request that arrives while
        it runs, and is reused for at most INVENTORY_REUSE_SECONDS unless this
        runtime changes a thread first. Changes written by other processes
        appear on the next build, as they did on the next poll. Each thread is
        sent as a list card (inventory_projection); an open conversation still
        reads its complete record.
        """
        archived = bool(archived)
        with self.inventory_lock:
            generation, build = self.inventory_generation, self.inventory_builds.get(archived)
            # Invalidation must not replace an unfinished build: every arriving
            # reader shares it, and the next read rebuilds the newer generation.
            if (build is None or build.done() and (
                    build.generation != generation or build.exception() is not None
                    or time.monotonic() - build.finished > INVENTORY_REUSE_SECONDS)):
                build = self.inventory_builds[archived] = Future()
                build.generation, build.finished = generation, None
                owner = True
            else:
                owner = False
        if owner:
            try:
                threads = self.list_work_threads(archived=archived, cards_only=True)
                encoded = json.dumps({"data": [list_card(thread) for thread in threads]}, separators=(",", ":")).encode()
            except BaseException as exc:
                build.finished = time.monotonic()
                build.set_exception(exc)
            else:
                build.finished = time.monotonic()
                build.set_result((encoded, entity_tag(encoded)))
        return build.result()

    def _event(self, message: dict) -> None:
        try:
            self._handle_event(message)
        finally:
            if self.due_output_writers or self.pending_output_files or self.evidence_output_writers:
                self._complete_output_io()

    def _handle_event(self, message: dict) -> None:
        method, params = message["method"], message.get("params") or {}
        if method.startswith(("turn/", "item/")) and ("item" in params or "turn" in params):
            params = application_context.authored_event(params)
            message = {**message, "params": params}
        if method != "turn/retry" and "retryDiagnostic" in params:
            params = {key: value for key, value in params.items() if key != "retryDiagnostic"}
        if method == "error" and params.get("willRetry") is True:
            # The provider owns retrying this same turn. Normalize only a bounded,
            # content-free observation; never replay input or retain its error body.
            from .retry_diagnostics import retry_diagnostic
            thread_id, turn_id = params.get("threadId"), params.get("turnId")
            with self.lock:
                if not turn_id or self.active.get(thread_id) != turn_id:
                    return
                history = self.histories.get(thread_id) or {}
                turn = next((t for t in history.get("turns", []) if t.get("id") == turn_id), {})
                diagnostic = retry_diagnostic(params, provider=self.loaded_clients.get(thread_id, "codex"),
                    thread_id=thread_id, turn_id=turn_id, observed_at=self.store.clock(),
                    previous=turn.get("retryDiagnostic"))
            method = "turn/retry"
            params = {"threadId": thread_id, "turnId": turn_id,
                      "turn": {"id": turn_id, "retryDiagnostic": diagnostic, "retryObserved": True}}
            message = {"method": method, "params": params}
        if method == "turn/completed" and self.closed:
            # Capture intent at receipt, before asynchronous persistence. A
            # controlled shutdown is not an unexpected provider interruption.
            params = {**params, "controlledShutdown": True}
        thread_id = params.get("threadId")
        outputs = list(getattr(self.frame_evidence, "outputs", None) or ())
        self.frame_evidence.outputs = None
        if thread_id and method.startswith(("turn/", "item/")):
            # Oversized outputs are shortened and written to their files before
            # the session lock, so publication, history and journal stay bounded.
            complete_params = params
            params = self._retain_event_output(thread_id, method, params)
            with self.lock:
                captures = self._captures_history(thread_id)
                needs_preload = captures and thread_id not in self.histories
            if needs_preload:
                self._load_history_unlocked(thread_id)
            if captures:
                self.store.transcripts.examine_live(thread_id)  # Its I/O never holds the session lock.
            unstored = unstored_output_items(params) if params is not complete_params else []
            # A complete output that could not be stored exists only in this frame. The
            # shortened frame is journaled after the output's evidence lines, so journal
            # recovery can publish it; a save commits only once the journal holds both.
            if unstored:
                kept = {output[:2] for output in outputs}
                outputs += [output for output in frame_outputs(complete_params, set(unstored))
                            if output[:2] not in kept]
        try:
            self._apply_event(message, method, params, thread_id, outputs)
        finally:
            if thread_id:
                self.store.transcripts.drain_live(thread_id)  # What the frame queued, in order.

    def _apply_event(self, message, method, params, thread_id, outputs=()) -> None:
        if method == "turn/completed":
            turn = params.get("turn") or {}
            if turn.get("status") == "completed":
                with self.lock:
                    history = self.histories.get(thread_id) or {}
                    latest = (history.get("turns") or [{}])[-1]
                    saved_items = latest.get("items", []) if latest.get("id") == turn.get("id") else []
                    notice = turn_notice(turn.get("items") or saved_items)
                if notice:
                    params = {**params, "turn": {**turn, "status": "failed", "error": {"message": notice},
                                                 "termination": dict(NOTICE_TERMINATION)}}
        public, review_stage = self.reviews.public_event(method, params) if hasattr(self, "reviews") else (params, False)
        live_journal_frame = None
        with self.lock:
            historical_completion = False
            if params.get("outputRefresh"):
                # A refresh of streamed output never reopens an item that has since finished
                # and never replaces a display of more received output.
                item = params.get("item") if isinstance(params.get("item"), dict) else {}
                current = self._history_item(self.histories.get(thread_id), str(params.get("turnId") or ""),
                                             str(item.get("id")))
                if stale_output_refresh(current, item):
                    return
            # A late completion for an older turn must not end a newer turn.
            if (method == "turn/completed" and thread_id in self.active
                    and self.active[thread_id] != params.get("turn", {}).get("id")):
                return
            if method == "turn/completed" and thread_id not in self.active:
                known = (self.histories.get(thread_id) or {}).get("turns") or []
                completed_id = params.get("turn", {}).get("id")
                historical_completion = bool(completed_id and any(turn.get("id") == completed_id for turn in known[:-1]))
            if method == "turn/retry":
                turn_id = params.get("turnId")
                turn = next((t for t in (self.histories.get(thread_id) or {}).get("turns", [])
                             if t.get("id") == turn_id), {})
                if self.active.get(thread_id) != turn_id or turn.get("status") in {"completed", "failed", "interrupted"}:
                    return
            activity = self.watchdog.observe(method, params) if hasattr(self, "watchdog") else None
            pending_delivery = getattr(self, 'delivery_inflight', {}).get(thread_id)
            if pending_delivery:
                incoming_turn = params.get('turnId') or params.get('turn', {}).get('id')
                if method == 'turn/started':
                    pending_delivery['turn_id'] = incoming_turn
                evidence = (method == 'item/agentMessage/delta'
                            or method in {'item/started', 'item/completed'} and params.get('item', {}).get('type') in
                               {'agentMessage', 'reasoning', 'commandExecution', 'toolCall'}
                            or method == 'turn/completed' and params.get('turn', {}).get('status') == 'completed')
                if self.loaded_clients.get(thread_id) == "antigravity":
                    # ACP also emits text and thought chunks for turns that
                    # the provider rejected before executing the prompt.
                    evidence = (params.get("item", {}).get("type") == "mcpToolCall"
                                or method == "turn/completed" and params.get("turn", {}).get("status") == "completed")
                if (evidence and incoming_turn and incoming_turn == pending_delivery['turn_id']
                        and not pending_delivery.get('confirmation_queued')):
                    token, batch = pending_delivery['token'], pending_delivery['batch']
                    self.persistence.submit(lambda token=token, batch=batch, incoming_turn=incoming_turn:
                        self.message_delivery.submitted(thread_id, token, batch,
                            evidence='provider_output', provider_turn_id=incoming_turn), key=thread_id)
                    pending_delivery['confirmation_queued'] = True
                if method == 'turn/completed':
                    self.delivery_inflight.pop(thread_id, None)
            if thread_id and method in {"turn/started", "turn/completed", "thread/closed"}:
                self.turn_revisions[thread_id] = self.turn_revisions.get(thread_id, 0) + 1
            if method == "bridge/disconnected":
                for loaded_id in self.loaded:
                    if self.loaded_clients.get(loaded_id) != "codex":
                        continue
                    self.turn_revisions[loaded_id] = self.turn_revisions.get(loaded_id, 0) + 1
            if self._captures_history(thread_id):
                transcripts = self.store.transcripts
                state = self._journal_state(thread_id)
                incoming = params.get("turn") if isinstance(params.get("turn"), dict) else {}
                turn_id = params.get("turnId") or incoming.get("id")
                # The frame's turn before the frame, for a checkpoint the frame follows.
                before = state({turn_id}) if transcripts.journal_needs_checkpoint(thread_id, turn_id) else None
                live_journal_frame = self._capture_history(method, params)
                if live_journal_frame is not None and "retryDiagnostic" in params:
                    # Review projections copy/redact native output before capture.
                    # This generated metadata must reach those projections too.
                    public = {**public, "retryDiagnostic": params["retryDiagnostic"]}
                if live_journal_frame is not None and method == "item/commandExecution/outputDelta":
                    accumulator = (self.output_accumulators.get(thread_id) or {}).get(
                        (str(turn_id or ""), str(params.get("itemId"))))
                    if accumulator is not None:
                        # Names the output revision this delta extends, as its records do.
                        live_journal_frame = {**live_journal_frame, REVISION_FIELD: accumulator.revision}
                if live_journal_frame is not None:
                    # Queued in application order; written once the lock is released.
                    transcripts.journal_live(thread_id, live_journal_frame, outputs=outputs, state=state,
                                             before=before)
            if (method == "item/completed" and params.get("item", {}).get("type") == "userMessage"
                    and self.starting_notification_context.get(thread_id, {}).get("origin") == "user"
                    and params.get("turnId")):
                accepted_turn = params["turnId"]
                self.persistence.submit(lambda: self.store.threads.user_turn_context(thread_id, accepted_turn), key=thread_id)
            if "id" in message:
                if hasattr(self, "runtime_update_requests"):
                    self.runtime_update_requests.add(thread_id)
                key = str(uuid.uuid4())
                self.requests[key] = {**message, "key": key, "received_at": self.store.clock()}
                self.execution.capture(thread_id)
                self._publish(method, params, requestKey=key)
                return
            if method == "serverRequest/resolved":
                resolved_threads = {v["params"].get("threadId") for v in self.requests.values()
                                    if v["id"] == params.get("requestId")}
                self.requests = {k: v for k, v in self.requests.items() if v["id"] != params.get("requestId")}
                for resolved_thread in resolved_threads:
                    self.execution.capture(resolved_thread)
            if method == "turn/started" and thread_id:
                self.active[thread_id] = params["turn"]["id"]
                self.execution.capture(thread_id)
            external = getattr(self, "external_work", None)
            if external and not review_stage and method in {"item/completed", "turn/completed"}:
                external.observe(method, params, pending_requests=self.requests.values())
            if method == "turn/completed" and thread_id:
                self.active.pop(thread_id, None)
                turn = params.get("turn", {})
                # A Muse request names its native turn; a background workflow's or a
                # continuation's request stays answerable after another turn ends.
                keeps_other_turns = self.loaded_clients.get(thread_id) == "muse"
                self.requests = {k: v for k, v in self.requests.items() if v["params"].get("threadId") != thread_id
                                 or self.loaded_clients.get(thread_id) == "kimi"
                                 or keeps_other_turns and v["params"].get("turnId") not in {None, turn.get("id")}}
                stopped = (turn.get("termination") or {}).get("origin") == "user"
                state = ("idle" if turn.get("status") == "completed" else "stopped" if stopped
                         else "failed" if turn.get("status") == "failed" else "interrupted")
                if not historical_completion:
                    self.execution.capture(thread_id, state=state, source="user_stop" if state == "stopped" else "provider_event",
                                           turn_id=turn.get("id"))
            disconnected = set()
            disconnected_turns = {}
            if method == "thread/closed" and thread_id:
                self._finish_outputs_locked(thread_id)
                self._save_history(thread_id)
                disconnected.add(thread_id)
            if method == "bridge/disconnected":
                disconnected = {t for t in self.loaded if self.loaded_clients.get(t) == "codex"}
                for loaded_id in disconnected:
                    self._finish_outputs_locked(loaded_id)
                    self._save_history(loaded_id)
            if disconnected:
                if not self.closed:
                    disconnected_turns = {t: self.active[t] for t in disconnected if self.active.get(t)}
                # This must not depend on a database write succeeding. Otherwise
                # a disconnected turn stays running and blocks idle/deploy gates.
                if external:
                    for identity in disconnected:
                        external.observe("disconnect", {"threadId": identity, "turnId": self.active.get(identity)})
                self.loaded.difference_update(disconnected)
                for identity in disconnected:
                    self.loaded_clients.pop(identity, None)
                self.active = {t: v for t, v in self.active.items() if t not in disconnected}
                self.requests = {k: v for k, v in self.requests.items() if v["params"].get("threadId") not in disconnected}
                for identity in disconnected:
                    self.execution.capture(identity, state="unknown", source="provider_disconnect",
                                           turn_id=disconnected_turns.get(identity))
            self._publish(method, public, **({"turnActivity": activity} if activity else {}))
            if not review_stage and (method == "turn/completed" or (method == "item/completed" and params.get("item", {}).get("type") == "agentMessage")):
                self._queue_public_output(method, params)
            if thread_id and method in {"item/started", "item/completed"} and spawns_subagent(params.get("item")):
                # The provider started, or heard from, a subagent of its own.
                self.synchronize_native_subagents(thread_id)
            if (
                method == "thread/tokenUsage/updated"
                and thread_id
                and thread_id in self.active
                and getattr(self, "projection", None) is not None
            ):
                saved_usage = self._persistence_event_params(method, params)
                saved_usage["usage_observed_at"] = self.store.clock()
                self.__dict__.setdefault("_pending_token_usage", {})[thread_id] = saved_usage
            elif method in {"turn/started", "turn/completed", "thread/closed", "bridge/disconnected", "thread/tokenUsage/updated"}:
                deferred_usage = self.__dict__.setdefault("_pending_token_usage", {}).pop(thread_id, None) if thread_id else None
                if deferred_usage is not None:
                    self.persistence.submit(
                        lambda deferred_usage=deferred_usage: self._persist_event("thread/tokenUsage/updated", deferred_usage, set()),
                        key=thread_id, coalesce="usage", required=False,
                    )
                saved_params = self._persistence_event_params(method, params)
                saved_params["usage_observed_at"] = self.store.clock()
                saved_params["turn_observed_at"] = saved_params["usage_observed_at"]
                if method == "turn/started":
                    saved_params["notification_context"] = self.starting_notification_context.get(thread_id)
                if method == "bridge/disconnected":
                    # Provider-wide notifications still have conversation-local barriers.
                    for identity in disconnected:
                        deferred = self.__dict__.get("_pending_token_usage", {}).pop(identity, None)
                        if deferred is not None:
                            self.persistence.submit(
                                lambda deferred=deferred: self._persist_event("thread/tokenUsage/updated", deferred, set()),
                                key=identity, coalesce="usage", required=False,
                            )
                        self.persistence.submit(lambda identity=identity: self._persist_event(
                            method, saved_params, {identity}, disconnected_turns), key=identity)
                else:
                    self.persistence.submit(lambda: self._persist_event(method, saved_params, disconnected, disconnected_turns),
                                            key=thread_id, coalesce="usage" if method == "thread/tokenUsage/updated" else None,
                                            required=method != "thread/tokenUsage/updated")

    def _queue_public_output(self, method, params):
        """Queue bounded public records, never copies of tool transcripts."""
        thread_id = params.get("threadId")
        turn = params.get("turn") or {}
        turn_id = params.get("turnId") or turn.get("id")
        if not thread_id or not turn_id:
            return
        from .desktop_runtime import _OWNED_DATABASES
        bound = getattr(self.store, "_interactive_bound_threads", None)
        if bound is not None and self.store._database_identity in _OWNED_DATABASES and thread_id not in bound:
            return
        items = [params.get("item") or {}] if method == "item/completed" else turn.get("items", [])
        for item in items:
            if (item.get("type") != "agentMessage" or not item.get("id")
                    or not isinstance(item.get("text"), str)
                    or item.get("phase") not in {None, "commentary", "final_answer"}):
                continue
            # SessionControl stores at most 64k characters for a public message.
            selected = {"id": item["id"], "type": "agentMessage", "text": item["text"][:64000],
                        "phase": item.get("phase")}
            public_params = {"threadId": thread_id, "turnId": turn_id, "item": selected}
            self.persistence.submit(lambda public_params=public_params: self._persist_public_output("item/completed", public_params),
                                    key=thread_id, coalesce=("public-message", turn_id, item["id"]))
        if method == "turn/completed":
            public_params = {"threadId": thread_id, "turn": {"id": turn_id, "status": turn.get("status")}}
            self.persistence.submit(lambda: self._persist_public_output("turn/completed", public_params), key=thread_id)

    def _persist_public_output(self, method, params):
        thread_id = params.get("threadId")
        if thread_id:
            with self.store.reading(), self.store._connection() as db:
                if not db.execute("SELECT 1 FROM interactive_bindings WHERE thread_id=?", (thread_id,)).fetchone():
                    return
        self.session_control.observe(method, params)

    @staticmethod
    def _persistence_event_params(method, params):
        """Retain only the bounded metadata each lifecycle callback consumes."""
        saved = {"threadId": params.get("threadId")}
        if method == "thread/tokenUsage/updated":
            usage = params.get("tokenUsage") or {}
            usage = usage if isinstance(usage, dict) else {}
            names = {"inputTokens", "outputTokens", "totalTokens", "cachedInputTokens", "cacheWriteInputTokens", "reasoningOutputTokens",
                     "input_tokens", "output_tokens", "total_tokens", "cached_input_tokens", "cache_write_input_tokens", "reasoning_output_tokens"}
            saved["tokenUsage"] = {}
            for key in ("total", "last"):
                counters = usage.get(key)
                saved["tokenUsage"][key] = {name: value for name, value in counters.items()
                                           if name in names and isinstance(value, (int, float))} if isinstance(counters, dict) else {}
            limit = usage.get("modelContextWindow")
            saved["tokenUsage"]["modelContextWindow"] = limit if isinstance(limit, (int, float)) else None
        elif method in {"turn/started", "turn/completed"}:
            turn = params.get("turn") or {}
            selected = {key: turn[key] for key in ("id", "status") if key in turn}
            if turn.get("error") is not None:
                error = turn["error"]
                if isinstance(error, dict):
                    error = error.get("message") or "The provider reported an error without a message."
                selected["error"] = str(error)[:8000]
            if isinstance(turn.get("termination"), dict):
                selected["termination"] = {"origin": turn["termination"].get("origin")}
            saved.update(turn=selected, controlledShutdown=bool(params.get("controlledShutdown")))
            if method == "turn/started":
                item = next((item for item in turn.get("items", []) if item.get("type") == "userMessage"), None)
                pieces, remaining = [], 100000
                for content in item.get("content", []) if item is not None else []:
                    text = content.get("text", "")
                    text = text[:remaining] if isinstance(text, str) else ""
                    piece = (("\n" if pieces else "") + text)[:remaining]
                    pieces.append(piece)
                    remaining -= len(piece)
                    if not remaining:
                        break
                saved["prompt"] = "".join(pieces) if item is not None else None
        return saved

    def _persist_event(self, method, params, disconnected, disconnected_turns=None):
        """Idempotent bookkeeping only: never replay a streamed event or prompt."""
        thread_id = params.get("threadId")
        if thread_id:
            # Codex also broadcasts lifecycle and usage events for its native
            # child agents. Those remain provider-owned; they are not app
            # conversations and have no coordination session to update. Keep
            # their in-memory activity/requests visible, but do this ownership
            # lookup on the persistence worker, never the provider reader.
            with self.store.reading(), self.store._connection() as db:
                if not db.execute("SELECT 1 FROM browser_sessions WHERE thread_id=?", (thread_id,)).fetchone():
                    return
        if method == "thread/tokenUsage/updated" and thread_id:
            usage = params.get("tokenUsage") or {}
            # The provider notification's total is cumulative, while last is
            # one model request (not a user turn). Never add either repeatedly.
            if self.store.get_session(thread_id)["client"] == "codex":
                totals = codex_totals(usage.get("total"))
                if totals:
                    self.store.usage.record_snapshot(
                        thread_id, provider="codex", native_id=thread_id,
                        source_key="codex-cumulative", totals=totals, raw=usage.get("total"),
                        coverage="complete", observed_at=params.get("usage_observed_at"))
                last = codex_totals(usage["last"]) if isinstance(usage.get("last"), dict) else {}
                if last or usage.get("modelContextWindow") is not None:
                    self.store.usage.record_context(
                        thread_id, provider="codex", native_id=thread_id,
                        used=last.get("total_tokens"), limit=usage.get("modelContextWindow"),
                        observed_at=params.get("usage_observed_at"))
                self._publish("thread/usage/updated", {"threadId": thread_id,
                              "usage": self.store.usage.summary(thread_id)})
            return
        if method in {"turn/started", "turn/completed"} and thread_id:
            incoming = params.get("turn", {}).get("id")
            with self.store._connection() as db:
                current = db.execute("SELECT turn_id, turn_started_at FROM work_threads WHERE thread_id = ?", (thread_id,)).fetchone()
            if current and incoming != current["turn_id"]:
                if method == "turn/completed" or (current["turn_started_at"] or 0) > params.get("turn_observed_at", float("inf")):
                    return  # A hook or newer runtime already advanced this turn.
        if hasattr(self, "schedules"):
            self.schedules.event(method, params)
        if method == "turn/started" and thread_id:
            prompt = params.get("prompt") if "prompt" in params else next((
                "\n".join(c.get("text", "") for c in item.get("content", []))
                for item in params["turn"].get("items", []) if item.get("type") == "userMessage"), None)
            self.store.threads.start_turn(thread_id, prompt=prompt, turn_id=params["turn"]["id"],
                                         notification_context=params.get("notification_context"),
                                         occurred_at=params.get("turn_observed_at"), hosted=True)
            if not self._touch_turn(thread_id, params["turn"]["id"], active=True):
                return
            with self.store._connection() as db:
                self.reviews.bind(db, thread_id, params["turn"]["id"])
        if method == "turn/completed" and thread_id:
            turn = params.get("turn", {})
            from .session_control import supervisor_interrupted
            supervised = supervisor_interrupted(self.store, thread_id, turn.get("id"))
            if turn.get("id") and (turn.get("termination") or {}).get("origin") == "user" and not supervised:
                self.store.threads.request_stop(thread_id, turn["id"])
            user_stop = self.store.threads.stop_requested(thread_id, turn.get("id"))
            update_recovery = getattr(self, "runtime_recovery_turns", {}).get(thread_id) == turn.get("id")
            deliberate = params.get("controlledShutdown", False) or user_stop or update_recovery or supervised
            unsuccessful = turn.get("status") in {"failed", "interrupted", "cancelled", "canceled"}
            status = turn.get("status", "completed")
            if (unsuccessful and user_stop) or status in {"cancelled", "canceled"}:
                status = "interrupted"
            self.message_delivery.finish_turn(thread_id, turn.get('id'), completed=status == 'completed')
            self.store.threads.finish_turn(thread_id, turn_id=turn.get("id"), status=status,
                                           occurred_at=params.get("turn_observed_at"))
            if not self._touch_turn(thread_id, turn.get("id"), active=False):
                return
            if unsuccessful and not deliberate and not self._is_auto_compaction(thread_id, turn.get("id")):
                notify_agent_failure(self.store, thread_id, event_key=["turn", turn.get("id")],
                                     stage="turn", error=turn.get("error") or
                                     "The provider interrupted this turn. Inspect native execution and tool outcomes before recovery.",
                                     turn_id=turn.get("id"))
            if status == "failed":
                error = turn.get("error") or ""
                if isinstance(error, dict):
                    error = error.get("message", "")
                if kind := provider_notice(error):
                    from .ui_error_alerts import record_provider_notice
                    record_provider_notice(self.store, thread_id, kind)
            automatic_compaction = self._finish_auto_compaction(thread_id, turn.get("id"))
            # A turn's end is when its provider subagents have finished.
            self.synchronize_native_subagents(thread_id, immediate=True)
            if turn.get("status") == "completed":
                self._after_completed_turn(thread_id, compacted=automatic_compaction)
            elif (automatic_compaction or (self.loaded_clients.get(thread_id) == "kimi" and
                    turn.get("trigger", {}).get("kind") == "contextCompaction")) and not user_stop:
                # A failed automatic compaction must not hold the user's queued work.
                self._after_completed_turn(thread_id, compacted=True)
            elif not (getattr(self, "runtime_handover", False) or update_recovery) or user_stop:
                self.queue.pause(thread_id, "The turn stopped or failed. Resume queued messages when ready.")
                self.inbox_wake.pause(thread_id, "The turn stopped or failed. Send a message to continue.",
                                     kind="stop" if user_stop else "supervisor" if supervised else "stop" if deliberate else "failure")
        for identity in disconnected:
            reason = ("Codex disconnected. Review queued messages before resuming."
                      if method == "bridge/disconnected" else "The thread closed. Reopen it to resume queued messages.")
            # A proven idle runtime handover preserves accepted, unsent work.
            # Unexpected provider disconnects retain the existing review guard.
            if not getattr(self, "runtime_handover", False):
                self.queue.pause(identity, reason)
            if identity in (disconnected_turns or {}):
                turn_id = disconnected_turns[identity]
                user_stop = self.store.threads.stop_requested(identity, turn_id)
                self.store.threads.finish_turn(identity, turn_id=turn_id, status="interrupted" if user_stop else "failed",
                                               occurred_at=params.get("turn_observed_at"))
                self.inbox_wake.pause(identity, reason, kind="stop" if user_stop else "unknown")
                if not user_stop:
                    notify_agent_failure(self.store, identity, event_key=["turn", turn_id],
                                         stage="disconnect", error=reason, turn_id=turn_id)
            self.store.end_session(identity)

    def _is_auto_compaction(self, thread_id, turn_id):
        with self.lock:
            if thread_id in self.provider_compactions:
                return False  # A turnless compaction; any turn now finishing is another one.
            return (thread_id in self.auto_compactions and self.auto_compactions[thread_id] in {None, turn_id}
                    or turn_id is not None and self.finished_auto_compactions.get(thread_id) == turn_id)

    def _finish_auto_compaction(self, thread_id, turn_id):
        """Whether ``turn_id`` was this thread's automatic compaction; repeatable for the same turn."""
        with self.lock:
            if thread_id in self.provider_compactions:
                return False  # A turnless compaction; any turn now finishing is another one.
            if thread_id in self.auto_compactions and self.auto_compactions[thread_id] in {None, turn_id}:
                self.auto_compactions.pop(thread_id)
                if turn_id is not None:
                    self.finished_auto_compactions[thread_id] = turn_id
                return True
            return turn_id is not None and self.finished_auto_compactions.get(thread_id) == turn_id

    # Providers whose long contexts Ribbon Field compacts between turns.
    AUTO_COMPACTION_CLIENTS = ("antigravity", "muse")

    def _after_completed_turn(self, thread_id, *, compacted=False):
        """Wake queued work, compacting a long Antigravity or Muse context first.

        This runs on the persistence worker. The provider request runs on its
        own thread. It marks the conversation active, so queued input and inbox
        wakes wait for the compaction's completion, then run on the compacted
        context.
        """
        client = self.loaded_clients.get(thread_id, "antigravity")
        provider = getattr(self, client, None) if client in self.AUTO_COMPACTION_CLIENTS else None
        # A /compact the user queued during the turn runs next instead.
        if (compacted or self.closed or provider is None or not hasattr(provider, "auto_compaction_due")
                or not provider.auto_compaction_due(thread_id) or self.queue.compaction_next(thread_id)):
            self.queue.wake()
            self.classifier.wake()
            return
        threading.Thread(target=self._auto_compact, args=(thread_id, provider, client),
                         name=f"{client}-auto-compaction", daemon=True).start()

    def _auto_compact(self, thread_id, provider, client="antigravity"):
        # Antigravity compaction is a native turn: its turn/completed ends the hold.
        # Muse compaction is a command ending with a compaction item; the provider
        # reports that end through _provider_compaction_settled.
        item_settled = client == "muse"
        try:
            with self._thread_lock(thread_id):
                record = self._record(thread_id)
                reviews = getattr(self, "reviews", None)
                if (self.closed or record.get("client") != client or record.get("archived")
                        or (reviews is not None and reviews.active(thread_id))
                        or self._close_pending(thread_id) or not provider.auto_compaction_due(thread_id)):
                    return
                params = {"threadId": thread_id, "cwd": record["cwd"], "model": record["model"],
                          "effort": record["effort"], "input": [{"type": "text", "text": "/compact"}],
                          **self._permission_options(record, turn=True)}
                if item_settled:
                    params["automatic"] = True
                with self.lock:
                    if thread_id in self.active:
                        return
                    self.active[thread_id] = None
                    self.auto_compactions[thread_id] = None
                    self.finished_auto_compactions.pop(thread_id, None)
                    if item_settled:
                        self.provider_compactions.add(thread_id)
                    self.starting_notification_context[thread_id] = {"origin": "compaction", "owner_thread_id": thread_id}
                provider.begin_auto_compaction(thread_id)
                try:
                    result = provider.request("thread/compact/start", params)
                except Exception:
                    provider.auto_compaction_failed(thread_id)
                    self._release_compaction_hold(thread_id)
                    logging.getLogger(__name__).warning("Automatic %s compaction did not start", client, exc_info=True)
                else:
                    if item_settled:
                        if not (isinstance(result, dict) and result.get("pending")):
                            self._release_compaction_hold(thread_id)  # A no-op, or already settled.
                    else:
                        turn_id = (result.get("turn") or {}).get("id") if isinstance(result, dict) else None
                        with self.lock:
                            if self.auto_compactions.get(thread_id, False) is None and turn_id:
                                self.auto_compactions[thread_id] = turn_id
                finally:
                    with self.lock:
                        self.starting_notification_context.pop(thread_id, None)
        except Exception:
            logging.getLogger(__name__).warning("Automatic %s compaction check failed", client, exc_info=True)
        finally:
            self.queue.wake()
            self.classifier.wake()

    def _release_compaction_hold(self, thread_id):
        """End a turnless compaction hold. Returns whether this call ended it."""
        with self.lock:
            held = thread_id in self.active and self.active[thread_id] is None
            if held and (thread_id in self.provider_compactions or thread_id in self.auto_compactions):
                self.active.pop(thread_id, None)
            else:
                held = False
            self.provider_compactions.discard(thread_id)
            if self.auto_compactions.get(thread_id, False) is None:
                self.auto_compactions.pop(thread_id, None)
            if held:
                self.execution.capture(thread_id)
        return held

    def _provider_compaction_settled(self, thread_id, outcome):
        """A turnless native compaction ended (any outcome): run held and queued work.

        A failed compaction neither pauses the queue nor notifies; the provider
        backs off before compacting automatically again.
        """
        if thread_id not in self.provider_compactions:
            return
        if self._release_compaction_hold(thread_id):
            self._publish("browser/changed", {"threadId": thread_id})
        self.queue.wake()
        self.classifier.wake()

    def _close_pending(self, thread_id):
        """A new turn would cancel a queued close; a closing thread is never compacted."""
        try:
            with self.store.reading(), self.store._connection() as db:
                return db.execute("""SELECT 1 FROM thread_close_requests WHERE thread_id = ?
                                     AND status IN ('queued', 'closing')""", (thread_id,)).fetchone() is not None
        except sqlite3.OperationalError:
            return False

    def _provider_compacting(self, thread_id):
        with self.lock:
            client = self.loaded_clients.get(thread_id)
            if client == "kimi":
                return thread_id in self.kimi.compactions
            if thread_id not in self.active or client not in self.AUTO_COMPACTION_CLIENTS:
                return False
            if thread_id in self.auto_compactions or thread_id in self.provider_compactions:
                return True
        provider = getattr(self, client, None)
        return bool(provider is not None and hasattr(provider, "compacting") and provider.compacting(thread_id))

    def _touch_turn(self, thread_id, turn_id, *, active):
        """A retried notification must never clear or revive another turn."""
        with self.store._connection() as db:
            activity = None
            if not active:
                row = db.execute("SELECT write_scope_json, scope_requested_at, activity FROM sessions WHERE session_id = ?",
                                 (thread_id,)).fetchone()
                if row is None:
                    raise CoordinationError(f"Session {thread_id} is not registered.")
                unfinished = (_json_scopes(row["write_scope_json"]) or row["scope_requested_at"] is not None
                              or row["activity"] in {"implementing", "validating", "planning", "waiting"})
                activity = "waiting" if unfinished else "idle"
            return bool(db.execute("""UPDATE sessions SET last_seen_at = ?,
                ended_at = CASE WHEN ? THEN NULL ELSE ended_at END,
                activity = COALESCE(?, activity), turn_active = ? WHERE session_id = ?
                AND EXISTS (SELECT 1 FROM work_threads t WHERE t.thread_id = sessions.session_id
                    AND t.turn_id IS ? AND (? = 0 OR NOT EXISTS (
                        SELECT 1 FROM turn_completions c WHERE c.thread_id = t.thread_id AND c.turn_key = t.turn_key)))""",
                (self.store.clock(), int(active), activity, int(active), thread_id, turn_id, int(active))).rowcount)

    def _load_history_unlocked(self, thread_id: str, *, for_update=False) -> dict:
        with self.lock:
            existing = self.histories.get(thread_id)
            if existing is not None:
                return existing
        saved = read_history(self.store, thread_id, for_update=for_update)
        loaded = saved if saved is not None else {"id": thread_id, "turns": []}
        restore_timing(self.store, loaded)
        with self.lock:
            current = self.histories.get(thread_id)
            if current is not None:
                return current
            self.histories[thread_id] = loaded
            if saved is None:
                self._dirty_history(thread_id)
            recovered = self._recovered_from_stale_journal(thread_id, loaded)
        if recovered:
            self._save_history(thread_id)
        return loaded

    def _recovered_from_stale_journal(self, thread_id: str, history: dict | None) -> bool:
        """Whether a history ends with a finished turn read from an uncommitted live journal.

        Committing that turn once also truncates the journal, so later loads
        neither recover nor write it again.
        """
        turns = (history or {}).get("turns") or []
        return bool(turns and turns[-1].get("recoveredFromLiveJournal")
                    and turns[-1].get("status") in {"completed", "failed", "interrupted"}
                    and thread_id not in self.active
                    and self.store.transcripts._has_nonempty_live(thread_id))

    def _commit_stale_journal(self, thread_id: str) -> None:
        """Load the full history in the background; the load commits a recovered turn."""
        from .browser_persistence import capturing_writes
        if capturing_writes():
            return  # Never inside a projected event's transaction; a later open recovers it.
        try:
            self.persistence.submit(lambda: self._load_history_unlocked(thread_id), key=thread_id,
                                    required=False, blocks_input=False)
        except RuntimeError:
            pass  # Closing; the next open recovers it.

    def _refresh_provider_outputs(self, thread_id: str) -> None:
        """Have an adapter that publishes streamed output in batches show all of it before a read."""
        refresh = getattr(getattr(self, "muse", None), "refresh_outputs", None)
        if refresh is not None:
            refresh(thread_id)

    def history_snapshot(self, thread_id: str) -> dict:
        self._refresh_provider_outputs(thread_id)
        self._load_history_unlocked(thread_id)
        with self.lock:
            snap, _ = self._snapshot_for_save_locked(thread_id)
        return copy.deepcopy(snap)

    def _snapshot_for_save_locked(self, thread_id: str) -> tuple[dict, int]:
        """Build an O(1) save snapshot under self.lock without copying finalized historical turns."""
        history = self.histories.get(thread_id)
        if history is None:
            history = {"id": thread_id, "turns": []}
        self._render_outputs_locked(thread_id)
        meta = {key: copy.deepcopy(value) for key, value in history.items() if key != "turns"}
        turns = list(history.get("turns") or [])
        if turns:
            active_id = self.active.get(thread_id)
            turns = [
                copy.deepcopy(turn)
                if idx == len(turns) - 1 or turn.get("status") == "inProgress" or (active_id and turn.get("id") == active_id)
                else turn
                for idx, turn in enumerate(turns)
            ]
        meta["turns"] = turns
        if isinstance(history, SavedHistory):
            meta = SavedHistory(meta)
            meta.legacy_coverage = history.legacy_coverage
        return meta, self.history_revisions.get(thread_id, 0)

    def _save_snapshot_locked(self, thread_id: str) -> tuple[dict, int]:
        """A snapshot to save, naming the last live journal entry it reflects.

        Taken under the session lock, which orders journal entries: the save commits only
        once the journal holds every entry through that mark, and then settles the journal.
        """
        snapshot, revision = self._snapshot_for_save_locked(thread_id)
        snapshot[LIVE_MARK_FIELD] = self.store.transcripts.live_mark(thread_id, self._journal_state(thread_id))
        return snapshot, revision

    def _captures_history(self, thread_id) -> bool:
        """Whether the conversation's provider events update its resident history and live
        journal: an open conversation, or a Claude conversation whose kept-alive process
        works without being open (a background turn), so readers see what it produces."""
        if not thread_id:
            return False
        if thread_id in self.loaded:
            return True
        claude = getattr(self, "claude", None)
        return claude is not None and thread_id in (getattr(claude, "connections", None) or {})

    def _release_unopened_history_locked(self, thread_id: str) -> None:
        """Drop the resident history of a conversation captured without being open once its
        saved rows hold it all; the next event or open reads it again."""
        history = self.histories.get(thread_id)
        claude = getattr(self, "claude", None)
        if (history is None or thread_id in self.loaded or thread_id in self.dirty_histories
                or claude is None or thread_id not in (getattr(claude, "connections", None) or {})
                or thread_id in self.active or thread_id in self.output_accumulators
                or any(turn.get("status") == "inProgress" for turn in history.get("turns") or [])):
            return
        self.histories.pop(thread_id, None)

    def _journal_state(self, thread_id: str):
        """Copies of the conversation's turns as they are now, for live journal checkpoints;
        called under the session lock. With None: every unfinished turn and the last turn."""
        def state(turn_ids):
            self._render_outputs_locked(thread_id)
            turns = (self.histories.get(thread_id) or {}).get("turns") or []
            if turn_ids is None:
                chosen = [turn for index, turn in enumerate(turns)
                          if index == len(turns) - 1 or turn.get("status") == "inProgress"]
            else:
                wanted = {str(turn_id) for turn_id in turn_ids}
                chosen = [turn for turn in turns if str(turn.get("id")) in wanted]
            return [retain_turn(copy.deepcopy(turn), None) if oversized(turn) else copy.deepcopy(turn)
                    for turn in chosen]
        return state

    def _history(self, thread_id: str) -> dict:
        if thread_id not in self.histories:
            saved = read_history(self.store, thread_id)
            loaded = saved if saved is not None else {"id": thread_id, "turns": []}
            restore_timing(self.store, loaded)
            self.histories[thread_id] = loaded
            if saved is None:
                self._dirty_history(thread_id)
        return self.histories[thread_id]

    def _dirty_history(self, thread_id):
        self.dirty_histories.add(thread_id)
        self.history_revisions[thread_id] = self.history_revisions.get(thread_id, 0) + 1

    def _save_history(self, thread_id: str) -> None:
        self._dirty_history(thread_id)
        from .browser_persistence import capturing_writes
        if capturing_writes():
            return  # The projection publishes history with its boundary commit.
        self.persistence.submit(lambda: self._persist_history(thread_id), key=thread_id, coalesce="history")

    def _persist_history(self, thread_id):
        self._load_history_unlocked(thread_id)
        with self.store._writer.measure_request("history.snapshot"), self.lock:
            if thread_id not in self.dirty_histories:
                return
            snapshot, revision = self._save_snapshot_locked(thread_id)
        yield from self.history_persistence.save_steps(thread_id, snapshot)
        with self.lock:
            if self.history_revisions.get(thread_id) == revision:
                self.dirty_histories.discard(thread_id)
            self._release_unopened_history_locked(thread_id)
        terminal_turns = {turn["id"]: turn["status"] for turn in snapshot.get("turns", [])
                          if turn.get("status") in {"completed", "failed", "interrupted"}}
        for provider in (self.claude, self.antigravity):
            discard = getattr(provider, "discard_persisted_completion", None)
            if discard is not None:
                discard(thread_id, terminal_turns)

    def _seed_history_search(self, thread_id, history):
        # TranscriptStore.save_turns enqueues finalized turns directly onto SearchStore's
        # isolated writer queue without acquiring state.sqlite3's writer lock.
        del thread_id, history

    def _remember_thread(self, thread: dict, *, copy_result=True) -> dict:
        thread_id = thread["id"]
        self._load_history_unlocked(thread_id)
        with self.lock:
            known_turns = {turn.get("id") for turn in self.histories[thread_id].get("turns", [])}
        needs_timing = any(turn.get("id") not in known_turns for turn in thread.get("turns", []))
        working = copy.deepcopy(thread)
        for turn in working.get("turns") or ():
            if isinstance(turn.get("items"), list):
                turn["items"] = [application_context.authored_item(item) for item in turn["items"]]
        if isinstance(working.get("turns"), list) and any(oversized(turn) for turn in working["turns"]):
            transcripts = self.store.transcripts
            store = lambda turn_id, item_id, text: transcripts.store_output(thread_id, turn_id, item_id, text)
            working["turns"] = [retain_turn(turn, store) for turn in working["turns"]]
        if needs_timing:
            restore_timing(self.store, working)
        for turn in working.get("turns") or []:
            # A provider's own history records a diagnostic-only turn as completed.
            if turn.get("status") == "completed" and (notice := turn_notice(turn.get("items") or [])):
                turn.update(status="failed", error={"message": notice}, termination=dict(NOTICE_TERMINATION))
        with self.lock:
            saved = self.histories[thread_id]
            preserve_timing(working, saved)
            from .retry_diagnostics import finish_retry
            saved_turns = {t.get("id"): t for t in saved.get("turns", [])}
            for turn in working.get("turns", []):
                turn.pop("retryDiagnostic", None)  # RF metadata never comes from native error text.
                turn.pop("retryObserved", None)
                previous = saved_turns.get(turn.get("id"), {})
                diagnostic = previous.get("retryDiagnostic")
                if diagnostic:
                    turn["retryDiagnostic"] = (diagnostic if turn.get("status") == "inProgress" else
                        finish_retry(diagnostic, turn.get("status"), self.store.clock()))
                if previous.get("retryObserved"):
                    turn["retryObserved"] = True
            for key, value in working.items():
                if key != "turns" and (key not in saved or saved[key] != value):
                    saved[key] = value
                    self._dirty_history(thread_id)
            turns_changed = False
            if working.get("turns"):
                if saved.get("turns") != working["turns"]:
                    turns_changed = True
                    saved["turns"] = working["turns"]
                    self._dirty_history(thread_id)
            elif working.get("status", {}).get("type") in {"idle", "notLoaded"} and thread_id not in self.active:
                for turn in saved.get("turns", []):
                    if turn.get("status") == "inProgress":
                        turn["status"] = "interrupted"
                        turns_changed = True
                        self._dirty_history(thread_id)
            if turns_changed:
                self.store.transcripts.rewind_live(thread_id, state=self._journal_state(thread_id))
            if thread_id in self.dirty_histories:
                self._save_history(thread_id)
            snap, _ = self._snapshot_for_save_locked(thread_id)
        # Internal reconciliation only inspects the saved turns. Public
        # readers still receive private copies of completed history.
        return copy.deepcopy(snap) if copy_result else snap

    def _capture_history(self, method: str, params: dict) -> dict | None:
        """Keep a display mirror for active turns; flush to SQLite only on turn completion."""
        if not method.startswith(("turn/", "item/")):
            return None
        thread = self._history(params["threadId"])
        incoming_turn = params.get("turn", {})
        turn_id = params.get("turnId") or incoming_turn.get("id")
        if not turn_id:
            return None
        self._dirty_history(params["threadId"])
        turns = thread.setdefault("turns", [])
        turn = next((t for t in turns if t["id"] == turn_id), None)
        if turn is None:
            turn = {"id": turn_id, "items": [], "status": "inProgress"}
            turns.append(turn)
        now = self.store.clock()
        diagnostic = turn.get("retryDiagnostic")
        if (diagnostic and diagnostic.get("willRetry") and (
                method in {"item/agentMessage/delta", "item/reasoning/summaryTextDelta", "item/reasoning/textDelta"}
                or method in {"item/started", "item/completed"} and params.get("item", {}).get("type") in {"agentMessage", "reasoning"})):
            # Tool output can continue during backoff; only fresh provider output
            # proves that the response stream has resumed.
            turn["retryDiagnostic"] = params["retryDiagnostic"] = {
                **diagnostic, "willRetry": False, "resumedAt": now}
        if method == "turn/started":
            set_time(incoming_turn, "startedAt", turn.get("startedAt") or now)
            from .retry_diagnostics import finish_retry
            for earlier in turns:
                diagnostic = earlier.get("retryDiagnostic")
                if earlier is not turn and diagnostic and diagnostic.get("willRetry"):
                    earlier["retryDiagnostic"] = finish_retry(diagnostic, "superseded", now)
        if method == "turn/completed":
            set_time(incoming_turn, "completedAt", turn.get("completedAt") or now)
            if "retryDiagnostic" in turn:
                from .retry_diagnostics import finish_retry
                incoming_turn["retryDiagnostic"] = finish_retry(turn.get("retryDiagnostic"), incoming_turn.get("status"), now)
        if turn.get("startedAt") is not None:
            set_time(incoming_turn, "startedAt", turn["startedAt"])
        if method == "turn/completed":
            # Streamed outputs end with their turn; completion items below may replace them.
            self._finish_outputs_locked(params["threadId"], turn_id)
            for item in turn.get("items") or []:
                # Output a handover checkpoint already holds completely is the stored output.
                promote_checkpoint(item.get(RETENTION_FIELD) if isinstance(item, dict) else None)
        turn.update({key: value for key, value in incoming_turn.items() if key != "items"})
        params["turnStartedAt"] = turn.get("startedAt")
        items = list(incoming_turn.get("items") or [])
        if params.get("item"):
            items.append(params["item"])
        for item in items:
            existing = next((i for i in turn["items"] if i["id"] == item["id"]), None)
            set_time(item, "timelineAt", (existing or {}).get("timelineAt") or now)
            if existing is None:
                turn["items"].append(copy.deepcopy(item))
                self._record_item_tool(params["threadId"], item)
            else:
                existing.update(copy.deepcopy(item))
                if RETENTION_FIELD not in item and any(
                        field in item and (item[field] is None or isinstance(item[field], str))
                        for field in RETAINED_FIELDS):
                    existing.pop(RETENTION_FIELD, None)  # Replaced, or restarted empty (null).
        item = next((i for i in turn["items"] if i["id"] == params.get("itemId")), None)
        if item and isinstance(params.get("delta"), str):
            if method == "item/commandExecution/outputDelta":
                self._append_output_locked(params["threadId"], turn_id, item, params["delta"])
            elif method == "item/agentMessage/delta":
                # Causal offsets travel with buffered publications. A public
                # snapshot can already contain a delta before that batch flushes.
                params["publicTextStartOffset"] = len(item.get("text") or "")
                item["text"] = (item.get("text") or "") + params["delta"]
                params["publicTextEndOffset"] = len(item["text"])
        if method in {"turn/started", "turn/completed"}:
            thread["status"] = {"type": "active" if method == "turn/started" else "idle"}
        if method == "turn/completed" or (method == "item/completed" and turn.get("status") != "inProgress" and params["threadId"] not in self.active):
            self._save_history(params["threadId"])
        # Journaled too, so the journal never holds a turn at an earlier state than its row.
        return {"method": method, "params": params}

    def _output_store(self, thread_id: str):
        transcripts = self.store.transcripts
        return lambda turn_id, item_id, text: transcripts.store_output(thread_id, turn_id, item_id, text, replace=True)

    def _take_accumulator(self, thread_id: str, turn_id: str, item_id) -> OutputAccumulator | None:
        with self.lock:
            accumulators = self.output_accumulators.get(thread_id)
            accumulator = accumulators.pop((turn_id, str(item_id)), None) if accumulators else None
            if accumulators is not None and not accumulators:
                self.output_accumulators.pop(thread_id, None)
        return accumulator

    def _retain_event_output(self, thread_id: str, method: str, params: dict) -> dict:
        """Shorten oversized item outputs in a provider event; the argument is not changed.

        A completion is paired with the accumulator of the same turn and item,
        whose file it reuses when the outputs are identical.
        """
        store = self._output_store(thread_id)
        item = params.get("item")
        if isinstance(item, dict):
            turn_id = str(params.get("turnId") or "")
            if method != "item/completed":
                seeded = self._seed_output(thread_id, turn_id, item)
                if seeded is not None:
                    return {**params, "item": seeded}
            accumulator = None
            if method == "item/completed" and item.get("id") is not None:
                accumulator = self._take_accumulator(thread_id, turn_id, item["id"])
            retained = retain_item(item, lambda item_id, text: store(turn_id, item_id, text), accumulator)
            return params if retained is item else {**params, "item": retained}
        turn = params.get("turn")
        if not isinstance(turn, dict) or not isinstance(turn.get("items"), list):
            return params
        turn_id = str(turn.get("id") or "")
        items, changed = [], False
        for entry in turn["items"]:
            if method != "turn/completed" and isinstance(entry, dict):
                seeded = self._seed_output(thread_id, turn_id, entry)
                if seeded is not None:
                    items.append(seeded)
                    changed = True
                    continue
            accumulator = (self._take_accumulator(thread_id, turn_id, entry["id"])
                           if method == "turn/completed" and isinstance(entry, dict) and entry.get("id") is not None
                           else None)
            retained = retain_item(entry, lambda item_id, text: store(turn_id, item_id, text), accumulator)
            changed = changed or retained is not entry
            items.append(retained)
        return {**params, "turn": {**turn, "items": items}} if changed else params

    def _seed_output(self, thread_id: str, turn_id: str, item: dict) -> dict | None:
        """Restart streaming from an unfinished snapshot's output; later deltas continue it.

        The snapshot is authoritative: what streamed before it is replaced, also by a snapshot
        without output (null), which restarts the item's output empty.
        """
        value = item.get("aggregatedOutput")
        if item.get("id") is None or "aggregatedOutput" not in item \
                or not (value is None or isinstance(value, str)) or is_display(item, value):
            return None
        item_id, transcripts = str(item["id"]), self.store.transcripts
        with self.lock:
            resident = thread_id in self.histories
            known = (turn_id, item_id) in (self.output_accumulators.get(thread_id) or {})
        if not resident or (not value and not known):
            return None
        restarted, value = value is None, value or ""
        previous = self._take_accumulator(thread_id, turn_id, item_id)
        if previous is not None and previous.matches(value):
            # The same snapshot again: streaming continues in the same file.
            accumulator = previous
            display, record = accumulator.render()
        else:
            if previous is not None:
                previous.abandon()
            accumulator = OutputAccumulator(lambda: transcripts.output_writer(thread_id, turn_id, item_id))
            accumulator.append(value)
            display, record = accumulator.render()
        writer = accumulator.due_writer()
        with self.lock:
            self.output_accumulators.setdefault(thread_id, {})[(turn_id, item_id)] = accumulator
        if writer is not None:
            with self.output_io_lock:
                self.due_output_writers.append(writer)
        seeded = {**item, "aggregatedOutput": None if restarted and not display else display}
        if record is None:
            seeded.pop(RETENTION_FIELD, None)
        else:
            seeded[RETENTION_FIELD] = record
        return seeded

    def retained_provider_message(self, message: dict) -> dict:
        """Return a provider message with oversized outputs shortened and stored."""
        params = message.get("params")
        method = message.get("method")
        if not isinstance(params, dict) or not isinstance(method, str) or not method.startswith(("turn/", "item/")):
            return message
        thread_id = params.get("threadId")
        retained = self._retain_event_output(thread_id, method, params) if thread_id else params
        return message if retained is params else {**message, "params": retained}

    def _append_output_locked(self, thread_id: str, turn_id: str, item: dict, delta: str) -> None:
        """Accumulate streamed command output in linear time with a bounded display."""
        item_id = str(item["id"])
        accumulators = self.output_accumulators.setdefault(thread_id, {})
        accumulator = accumulators.get((turn_id, item_id))
        if accumulator is None:
            transcripts = self.store.transcripts
            accumulator = accumulators[(turn_id, item_id)] = OutputAccumulator.resume(
                item.get("aggregatedOutput"), item.get(RETENTION_FIELD),
                lambda: transcripts.output_writer(thread_id, turn_id, item_id))
        accumulator.append(delta)
        writer = accumulator.due_writer()
        if writer is not None:
            with self.output_io_lock:
                self.due_output_writers.append(writer)
        if accumulator.due():
            apply_display(item, "aggregatedOutput", *accumulator.render())

    @staticmethod
    def _history_item(history: dict | None, turn_id: str, item_id: str) -> dict | None:
        for turn in reversed((history or {}).get("turns") or []):
            if str(turn.get("id") or "") == turn_id:
                return next((item for item in reversed(turn.get("items") or [])
                             if isinstance(item, dict) and str(item.get("id")) == item_id), None)
        return None

    def _render_outputs_locked(self, thread_id: str | None = None) -> None:
        """Bring the displays of streaming outputs up to date before a read copies them."""
        groups = (list(self.output_accumulators.items()) if thread_id is None
                  else [(thread_id, self.output_accumulators.get(thread_id))])
        for identity, accumulators in groups:
            if not accumulators:
                continue
            history = self.histories.get(identity)
            for (turn_id, item_id), accumulator in accumulators.items():
                if accumulator.unrendered:
                    item = self._history_item(history, turn_id, item_id)
                    if item is not None:
                        apply_display(item, "aggregatedOutput", *accumulator.render())

    def _finish_outputs_locked(self, thread_id: str, turn_id: str | None = None) -> None:
        """Give outputs still streaming their final displays; their files publish after the lock.

        With ``turn_id`` only that turn's outputs end; otherwise every output of the thread.
        """
        remaining = self.output_accumulators.pop(thread_id, None)
        if not remaining:
            return
        if turn_id is None:
            accumulators = remaining
        else:
            accumulators = {key: value for key, value in remaining.items() if key[0] == turn_id}
            kept = {key: value for key, value in remaining.items() if key[0] != turn_id}
            if kept:
                self.output_accumulators[thread_id] = kept
        history = self.histories.get(thread_id)
        for (turn_id, item_id), accumulator in accumulators.items():
            writer, accumulator.writer = accumulator.writer, None
            if writer is not None and not accumulator.complete:
                # Output resumed without its beginning is kept as evidence, after the lock.
                with self.output_io_lock:
                    self.evidence_output_writers.append(writer)
                writer = None
            display, record = accumulator.render()
            if record is not None and writer is not None:
                record["storedBytes"] = writer.size
            item = self._history_item(history, turn_id, item_id)
            if item is not None:
                apply_display(item, "aggregatedOutput", display, record)
            if writer is not None:
                with self.output_io_lock:
                    self.pending_output_files.append(
                        (thread_id, turn_id, item_id, writer, record.get(REVISION_FIELD) if record else None))

    def _complete_output_io(self) -> None:
        """Flush due output batches and publish finished files, outside the session lock."""
        with self.output_io_lock:
            writers, self.due_output_writers = self.due_output_writers, []
            # Each finished writer is claimed by one caller and stays listed until published,
            # so a journal truncation flushes it first.
            finished, self.pending_output_files = self.pending_output_files, []
            for entry in finished:
                self.publishing_output_files[id(entry[3])] = entry
            evidence, self.evidence_output_writers = self.evidence_output_writers, []
        saved: set[str] = set()
        for writer in writers:
            try:
                # Descriptors are closed between batches, so many outputs never hold many open files.
                writer.release()
            except OSError:
                logging.getLogger(__name__).exception("Could not write streamed command output")
        for writer in evidence:
            writer.abandon(keep=True)
        for thread_id, turn_id, item_id, writer, revision in finished:
            try:
                stored = writer.finish()
            except OSError:
                logging.getLogger(__name__).exception("Could not publish streamed command output")
                stored = None
            with self.output_io_lock:
                self.publishing_output_files.pop(id(writer), None)
            with self.lock:
                item = self._history_item(self.histories.get(thread_id), turn_id, item_id)
                record = item.get(RETENTION_FIELD) if item is not None else None
                # Only the revision this writer finished, still awaiting its digest, describes the file;
                # a later revision of the item, even one of the same length, keeps its own output.
                if (not isinstance(record, dict) or revision is None or record.get(REVISION_FIELD) != revision
                        or "storedSha256" in record or "contentSha256" in record
                        or record.get("storedBytes") != writer.size):
                    continue
                # The SHA-256 is known once the file is published; a download needs it.
                if stored is not None:
                    mark_stored(record, *stored)
                else:
                    unmark_stored(record)
                saved.add(thread_id)
        for thread_id in saved:
            # The saved row must record the published digest, or a cold read cannot serve the file.
            self._save_history(thread_id)

    def flush_streaming_outputs(self, thread_id: str | None = None, items=None) -> bool:
        """Write every buffered streamed byte to its output file (before the journal is truncated).

        Returns False when any output could not be written.
        """
        with self.lock:
            if items is not None:
                accumulators = self.output_accumulators.get(thread_id) or {}
                writers = [accumulators[key].writer for key in items
                           if key in accumulators and accumulators[key].writer is not None]
            else:
                writers = [accumulator.writer
                           for identity, accumulators in self.output_accumulators.items()
                           if thread_id is None or identity == thread_id
                           for accumulator in accumulators.values() if accumulator.writer is not None]
        if items is None:
            with self.output_io_lock:
                # Finished outputs waiting to be published hold buffered bytes too.
                writers += [entry[3] for entry in
                            [*self.pending_output_files, *self.publishing_output_files.values()]
                            if thread_id is None or entry[0] == thread_id]
        flushed = True
        for writer in writers:
            try:
                writer.release()
            except OSError:
                if writer.published:
                    continue  # Published concurrently; every byte is in its file.
                logging.getLogger(__name__).exception("Could not write streamed command output")
                flushed = False
        return flushed

    def record_recovered_outputs(self, thread_id: str, outputs: dict) -> None:
        """Record outputs journal recovery published, on resident items still describing them.

        ``outputs`` maps (turn, item) to (size, SHA-256, characters, revision), where the
        revision is the record's ``outputRevision`` (None for a complete value, which is
        identified by its digest). An item whose record has since changed, describes
        another revision or names another digest, is left alone.
        """
        with self.lock:
            history = self.histories.get(thread_id)
            for (turn_id, item_id), (size, digest, characters, revision) in outputs.items():
                item = self._history_item(history, turn_id, item_id)
                record = item.get(RETENTION_FIELD) if isinstance(item, dict) else None
                if not isinstance(record, dict) or record.get(REVISION_FIELD) != revision:
                    continue
                # Every new revision carries its own revision or digest; a record with
                # neither is the saved record the recovery read.
                expected = record.get("contentSha256") or record.get(RECEIVED_DIGEST_FIELD)
                if ("storedSha256" not in record and record.get("characters") == characters
                        and expected in (None, digest)
                        and (turn_id, item_id) not in (self.output_accumulators.get(thread_id) or {})):
                    mark_stored(record, size, digest)

    def journal_frame_evidence(self, outputs) -> None:
        """Keep (turn, item, complete output) on evidence lines of the journal entry of the next
        frame this thread applies, for outputs no file holds yet."""
        self.frame_evidence.outputs = list(outputs)

    def journal_failed(self, thread_id: str) -> None:
        """A live journal write failed: save, which first writes a new journal of the session's
        turns (see TranscriptStore.live_mark), so the journal is current again."""
        with self.lock:
            if thread_id in self.histories:
                self._save_history(thread_id)

    def settle_live_journal(self, thread_id: str, mark: int, *, keep: bool = False) -> None:
        """After rows reflecting the journal through ``mark`` committed, retire what they make
        redundant (see TranscriptStore.settle_live).

        A journal holding streamed characters that no output file holds yet is moved aside,
        not removed.
        """
        written = self.flush_streaming_outputs(thread_id)
        transcripts = self.store.transcripts
        transcripts.examine_live(thread_id)
        with self.lock:
            keep = keep or not (written and self._outputs_written_locked(thread_id))
            transcripts.settle_live(thread_id, mark, state=self._journal_state(thread_id), keep=keep)
        # Written by the journal writer, never by the persistence worker calling here.
        transcripts.request_drain(thread_id)

    def _outputs_written_locked(self, thread_id: str) -> bool:
        """Whether every shortened output of the thread's unfinished turns is in a published file.

        Otherwise the live journal holds characters that only this process's unpublished file
        has (which a restarted process never adopts), and is moved aside rather than removed.
        """
        for turn in (self.histories.get(thread_id) or {}).get("turns") or []:
            if turn.get("status") != "inProgress":
                continue
            for item in turn.get("items") or []:
                if not isinstance(item, dict) or "aggregatedOutput" not in item:
                    continue  # Other providers' outputs are written by their own adapters.
                record = item.get(RETENTION_FIELD)
                if not isinstance(record, dict) or "storedBytes" in record:
                    continue
                if "contentSha256" in record:
                    return False
                if record.get("omittedCharacters"):
                    return False  # Streaming, or finished in a file not yet published.
        return True

    def checkpoint_streaming_outputs(self) -> None:
        """Publish every streaming output so far, for a handover; streaming continues from it.

        Records carry the checkpoint so the next runtime continues the same file.
        """
        with self.lock:
            entries = [(thread_id, turn_id, item_id, accumulator)
                       for thread_id, accumulators in self.output_accumulators.items()
                       for (turn_id, item_id), accumulator in accumulators.items()]
        checkpointed = []
        for thread_id, turn_id, item_id, accumulator in entries:
            try:
                if accumulator.checkpoint() is not None:
                    checkpointed.append((thread_id, turn_id, item_id, accumulator))
            except OSError:
                logging.getLogger(__name__).exception("Could not checkpoint streamed command output")
        with self.lock:
            for thread_id, turn_id, item_id, accumulator in checkpointed:
                item = self._history_item(self.histories.get(thread_id), turn_id, item_id)
                if item is not None:
                    apply_display(item, "aggregatedOutput", *accumulator.render())
                    self._dirty_history(thread_id)

    def _abandon_outputs(self) -> None:
        with self.lock:
            groups, self.output_accumulators = self.output_accumulators, {}
        for accumulators in groups.values():
            for accumulator in accumulators.values():
                accumulator.abandon()
        self._complete_output_io()

    TOOL_ITEMS = {"commandExecution": "run", "fileChange": "edit", "mcpToolCall": "tool", "webSearch": "read"}

    def _record_item_tool(self, thread_id: str, item: dict) -> None:
        """Remember what a Codex turn is doing from its streamed items; best effort."""
        kind = self.TOOL_ITEMS.get(item.get("type")) if isinstance(item, dict) else None
        if not kind:
            return
        try:
            if item["type"] == "commandExecution":
                command = item.get("command")
                label = " ".join(str(part) for part in command) if isinstance(command, list) else str(command or "")
            elif item["type"] == "fileChange":
                changes = item.get("changes") or []
                label = ", ".join(str(change.get("path")) for change in changes[:3]
                                  if isinstance(change, dict) and change.get("path"))
            elif item["type"] == "mcpToolCall":
                label = ".".join(str(item.get(key)) for key in ("server", "tool") if item.get(key))
            else:
                label = str(item.get("query") or "")
            item_type = item["type"]
            self.persistence.submit(lambda: self.store.record_tool(thread_id, item_type, label, kind=kind),
                                    key=thread_id, coalesce="tool", required=False)
        except Exception:  # noqa: BLE001 -- activity must never break history capture.
            return

    @staticmethod
    def _request_rollout(rpc: CodexRPC, method: str, params: dict) -> dict:
        # Codex can acknowledge the first turn after creating the rollout but
        # before writing its metadata. Retry only that read failure, for at most
        # 750 ms of backoff; never replay the accepted turn or mask a lasting error.
        for delay in (0.05, 0.1, 0.2, 0.4, None):
            try:
                return rpc.request(method, params)
            except CoordinationError as exc:
                message = str(exc)
                empty_rollout = ("failed to read session metadata " in message
                                 and ": rollout at " in message and message.endswith(" is empty"))
                if delay is None or not empty_rollout:
                    raise
                time.sleep(delay)

    @classmethod
    def _query_thread(cls, rpc: CodexRPC, thread_id: str, *, include_turns: bool) -> dict:
        return cls._request_rollout(rpc, "thread/read", {"threadId": thread_id, "includeTurns": include_turns})["thread"]

    def _query_history(self, rpc, thread_id: str) -> dict:
        """Read a Codex conversation, requesting only the turns not already saved here.

        An index without items names every turn and its outcome. The newest page
        and each turn whose saved copy is absent, unfinished or different come
        from Codex; the rest are the saved copies. No reply grows with the
        length of the conversation.
        """
        thread = self._query_thread(rpc, thread_id, include_turns=False)
        saved = {}
        if self.store.threads.is_browser_session(thread_id):
            self._load_history_unlocked(thread_id)
            with self.lock:
                # Finished turns are replaced, never edited, so references suffice.
                saved = {turn.get("id"): turn for turn in self.histories[thread_id].get("turns", [])
                         if turn.get("id") != self.active.get(thread_id)}
        request = functools.partial(self._request_rollout, rpc)
        try:
            index = [turn for page in turn_pages(request, thread_id, limit=HISTORY_INDEX_TURNS, items="notLoaded")
                     for turn in page]
            required = {turn["id"] for turn in index if not self._saved_turn_current(saved.get(turn["id"]), turn)}
            fetched = {}
            if index:
                for page in turn_pages(request, thread_id, limit=HISTORY_PAGE_TURNS, items="full"):
                    for turn in page:
                        fetched.setdefault(turn["id"], turn)
                    if required <= fetched.keys():
                        break
        except CoordinationError as exc:
            if before_first_message(exc):
                # A new conversation without paginated history. A turn may already
                # be under way here, so keep what this runtime holds.
                with self.lock:
                    thread["turns"] = copy.deepcopy(self.histories.get(thread_id, {}).get("turns", []))
                return thread
            if not turn_pages_unsupported(exc):
                raise
            return self._query_thread(rpc, thread_id, include_turns=True)
        indexed = {turn["id"] for turn in index}
        if missing := required - fetched.keys():
            # Reverted between the two requests. Never present it as an empty turn.
            index = [turn for turn in index if turn["id"] not in missing]
        # A turn that began after the index was read is newer than all of it.
        began = [turn for identity, turn in fetched.items() if identity not in indexed]
        thread["turns"] = [fetched.get(turn["id"]) or saved[turn["id"]] for turn in reversed(index)] + began[::-1]
        return thread

    @staticmethod
    def _saved_turn_current(saved: dict | None, native: dict) -> bool:
        if (saved is None or saved.get("status") not in TERMINAL_TURNS or native.get("status") not in TERMINAL_TURNS
                or saved.get("recoveredFromLiveJournal")):
            return False
        # A diagnostic-only turn is recorded here as failed and by Codex as completed.
        return saved["status"] == native["status"] or (
            native["status"] == "completed" and saved.get("termination") == NOTICE_TERMINATION)

    def _archive_provider_thread(self, thread_id: str) -> None:
        """Archive the provider's thread; an archive Codex already made is success."""
        # Both entry points (close and session settings) and every local
        # input path (send, queue enqueue/dispatch, reopen) hold this
        # thread's lock for the whole call, so no local newer input can
        # interleave with the request below. The snapshot guards the paths
        # that lock cannot: provider events and other runtimes.
        started_at = time.time()
        with self.lock:
            snapshot = (thread_id in self.active,
                        {key for key, request in self.requests.items()
                         if request["params"].get("threadId") == thread_id},
                        thread_id in self.loaded,
                        self.history_revisions.get(thread_id, 0),
                        self.turn_revisions.get(thread_id, 0))
            idle_before = not snapshot[0] and not snapshot[1]
        try:
            self._rpc(thread_id).request("thread/archive", {"threadId": thread_id})
        except CoordinationError as exc:
            # An interrupted close, or an archive made outside Ribbon Field,
            # leaves the rollout archived while this runtime's record is open.
            if archived_rollout_reported_missing(exc, thread_id):
                return
            # A lost acknowledgement has the same shape, except that Codex
            # archived the rollout and the response then timed out. Accept
            # only fresh native evidence for this request as its receipt,
            # and only while the close is still the current unchanged idle
            # state: no newer turn, provider request, queued input or
            # reopen may have arrived for the conversation in the meantime.
            # Anything else keeps the original timeout, with no replay.
            if not archived_rollout_after_archive_timeout(exc, thread_id, since=started_at):
                raise
            with self.lock:
                unchanged = (idle_before and thread_id not in self.active
                             and not any(request["params"].get("threadId") == thread_id
                                         for request in self.requests.values())
                             and (thread_id in self.loaded) == snapshot[2]
                             and self.history_revisions.get(thread_id, 0) == snapshot[3]
                             and self.turn_revisions.get(thread_id, 0) == snapshot[4])
            if not unchanged or not self._archive_still_current(thread_id, since=started_at):
                raise

    def _archive_still_current(self, thread_id: str, *, since: float) -> bool:
        """Whether no queued input or record change postdates an archive request."""
        try:
            with self.store.reading(), self.store._connection() as db:
                tables = {row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'")}
                record = (db.execute("SELECT archived FROM browser_sessions WHERE thread_id = ?",
                                     (thread_id,)).fetchone() if "browser_sessions" in tables else None)
                if record is None or record[0]:
                    return False
                if "browser_message_queue" in tables and db.execute(
                        """SELECT 1 FROM browser_message_queue WHERE thread_id = ?
                           AND (state IN ('queued', 'sending') OR created_at > ?) LIMIT 1""",
                        (thread_id, since)).fetchone():
                    return False
            return True
        except Exception:
            return False

    def _resume_provider_thread(self, rpc, thread_id: str, record: dict) -> dict:
        """Resume the provider's thread, restoring a rollout Codex holds archived."""
        parameters = {"threadId": thread_id, "excludeTurns": True, **self._options(record)}
        try:
            return rpc.request("thread/resume", parameters)
        except CoordinationError as exc:
            if not archived_rollout_reported_missing(exc, thread_id):
                raise
        # Every caller resumes a conversation this runtime records as open, so
        # restoring the rollout is the whole reconciliation: both records then agree.
        rpc.request("thread/unarchive", {"threadId": thread_id})
        return rpc.request("thread/resume", parameters)

    def _query_provider_thread(self, rpc, thread_id: str, *, include_turns: bool) -> dict:
        """Read the provider's thread, restoring a rollout Codex holds archived.

        A conversation this runtime records as closed is archived again after
        the read, so the two records continue to agree.
        """
        def query():
            if include_turns:
                return self._query_history(rpc, thread_id)
            return self._query_thread(rpc, thread_id, include_turns=False)

        try:
            return query()
        except CoordinationError as exc:
            if not archived_rollout_reported_missing(exc, thread_id):
                raise
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT archived FROM browser_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
        rpc.request("thread/unarchive", {"threadId": thread_id})
        try:
            return query()
        finally:
            if row is not None and row["archived"]:
                try:
                    rpc.request("thread/archive", {"threadId": thread_id})
                except CoordinationError:
                    logging.getLogger(__name__).warning(
                        "Codex did not archive closed conversation %s again after its history was read.", thread_id,
                        exc_info=True)

    def _stored_thread(self, thread_id: str) -> dict:
        # Some Codex builds cannot list turns for a loaded paginated thread,
        # but can read its persisted history on a connection that never resumes it.
        with self.history_lock:
            if self.closed:
                raise CoordinationError("Browser sessions are closed.")
            if self.history_rpc is None:
                self.history_rpc = self.rpc_factory(self.store, lambda event: None)
            try:
                return self._query_provider_thread(self.history_rpc, thread_id, include_turns=True)
            except CoordinationError:
                self.history_rpc.close()
                self.history_rpc = None
                raise

    def _read_thread(self, thread_id: str, *, copy_result=True) -> dict:
        provider = self._rpc(thread_id)
        if provider is not self.rpc:
            reconcile = getattr(provider, "reconcile_history", None)
            if callable(reconcile):
                # This runtime already owns the authoritative event mirror.
                # Adapter state supplies outcomes not yet delivered as events;
                # reading its older SQLite copy would require an unnecessary
                # save barrier and a second full transcript decode.
                self._load_history_unlocked(thread_id)
                with self.lock:
                    snap, revision = self._snapshot_for_save_locked(thread_id)
                thread = reconcile(thread_id, copy.deepcopy(snap))
                with self.lock:
                    current_rev = self.history_revisions.get(thread_id, 0)
                if revision != current_rev:
                    return self.history_snapshot(thread_id)
                thread["historyUnavailable"] = False
                return self._remember_thread(thread)
            # Normalized provider histories read our SQLite mirror. Flush this
            # conversation before that read so a completed live turn cannot be
            # replaced by its older saved in-progress version. Browser snapshot
            # reads bypass this internal reconciliation path entirely.
            with self.lock:
                revision = self.history_revisions.get(thread_id, 0)
            self._await_persistence(thread_id)
            thread = self._query_thread(provider, thread_id, include_turns=True)
            with self.lock:
                current_rev = self.history_revisions.get(thread_id, 0)
            if revision != current_rev:
                return self.history_snapshot(thread_id)
            thread["historyUnavailable"] = False
            return self._remember_thread(thread)
        with self.lock:
            revision = self.history_revisions.get(thread_id, 0)
        try:
            thread = self._query_provider_thread(provider, thread_id, include_turns=True)
        except CoordinationError as exc:
            if "list_turns is not supported" not in str(exc):
                raise
            # Failure is local to this read, not a server-wide capability switch.
            thread = self._query_provider_thread(self._rpc(thread_id), thread_id, include_turns=False)
            try:
                stored = self._stored_thread(thread_id)
            except CoordinationError:
                thread["historyUnavailable"] = True
                return self._remember_thread(thread)
            self._load_history_unlocked(thread_id)
            with self.lock:
                turns = copy.deepcopy(stored.get("turns", []))
                by_id = {turn["id"]: turn for turn in turns}
                for cached in self.histories[thread_id].get("turns", []):
                    persisted = by_id.get(cached["id"])
                    if persisted is None:
                        turns.append(copy.deepcopy(cached))
                    elif persisted.get("status") == "inProgress" or self.active.get(thread_id) == cached["id"]:
                        items = {item["id"]: item for item in persisted.get("items", [])}
                        items.update({item["id"]: copy.deepcopy(item) for item in cached.get("items", [])})
                        persisted.update(copy.deepcopy(cached))
                        persisted["items"] = list(items.values())
                thread["turns"] = turns
                thread["historyUnavailable"] = False
            return self._remember_thread(thread)
        self._load_history_unlocked(thread_id)
        with self.lock:
            if revision != self.history_revisions.get(thread_id, 0):
                snap, _ = self._snapshot_for_save_locked(thread_id)
                return copy.deepcopy(snap)
            cached = {turn["id"]: turn for turn in self.histories[thread_id].get("turns", [])}
            for turn in thread.get("turns", []):
                current = cached.get(turn["id"])
                if current is not None and turn.get("status") == "inProgress":
                    items = {item["id"]: item for item in turn.get("items", [])}
                    items.update({item["id"]: copy.deepcopy(item) for item in current.get("items", [])})
                    turn.update(copy.deepcopy(current))
                    turn["items"] = list(items.values())
        thread["historyUnavailable"] = False
        return self._remember_thread(thread, copy_result=copy_result)

    def events_after(self, sequence: int, timeout=15) -> dict:
        # Stream readers need only committed events and their contiguous cursor.
        with self.events_changed:
            deadline = time.monotonic() + timeout
            while not self.closed:
                visible_seq = (min(self._inflight_sequences) - 1) if self._inflight_sequences else self.sequence
                if visible_seq > sequence:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.events_changed.wait(remaining)
            visible_seq = (min(self._inflight_sequences) - 1) if self._inflight_sequences else self.sequence
            reset = sequence > self.sequence or bool(self.events and sequence < self.events[0]["seq"] - 1)
            cursor_seq = visible_seq if reset else max(sequence, visible_seq)
            return {
                "seq": cursor_seq,
                "reset": reset,
                "events": [e for e in self.events if sequence < e["seq"] <= visible_seq],
            }

    def completions_after(self, sequence: int) -> dict:
        batch = self.store.threads.completions_after(sequence)
        batch["events"] = [event for event in batch["events"]
                           if event["attention"] != "archived" and self.allows_thread(event["thread_id"], cwd=event["cwd"])
                           and not (event["snoozed_until"] and event["snoozed_until"] > self.store.clock())
                           and self.completion_notification_allowed(event["id"])]
        self.label_notifications(batch["events"])
        return batch

    def completion_notification_allowed(self, completion_id: int) -> bool:
        if type(completion_id) is not int or completion_id <= 0:
            raise CoordinationError("Choose a valid turn completion.")
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT * FROM turn_completions WHERE id = ?", (completion_id,)).fetchone()
            context = db.execute("SELECT * FROM turn_notification_context WHERE thread_id = ? AND turn_key = ?",
                                 (row["thread_id"], row["turn_key"])).fetchone() if row else None
            checkpoint = db.execute("SELECT * FROM thread_checkpoints WHERE id = ?", (context["checkpoint_id"],)).fetchone() if context else None
            if context and context["silent_completed"]:
                return False
            owners = notification_policy.available_owners(db, self.store)
            automatic = bool(row and db.execute("SELECT 1 FROM messages WHERE recipient_session_id = ? AND wake_turn_id = ? LIMIT 1",
                                                (row["thread_id"], row["turn_key"])).fetchone())
        if row is None:
            raise CoordinationError("Turn completion not found.")
        thread = self.work_thread(row["thread_id"], history=False)
        if context and context["silent_requested"] and row["status"] in {"failed", "completed"}:
            # A requested completion that was not silent had a failure or a persisted user need.
            return thread["attention"] != "archived" and not thread["snoozed"]
        review_notification = self.reviews.notification(row)
        if review_notification is not None:
            return review_notification and thread["attention"] != "archived" and not thread["snoozed"]
        if (context and context["origin"] == "coordination" and checkpoint and checkpoint["next_actor"] == "user"
                and (thread["turn_key"] != row["turn_key"] or
                     row["id"] <= thread["handled_completion_id"] and checkpoint["id"] <= thread["handled_checkpoint_id"])):
            return False  # The user already answered or handled this escalation.
        # Evaluate the completed turn, not a newer user follow-up or checkpoint.
        if context:
            thread.update(notification_context=dict(context), checkpoint=dict(checkpoint) if checkpoint else None,
                          checkpoint_stale=False)
        elif thread["turn_key"] != row["turn_key"]:
            thread.update(notification_context=None, checkpoint=None, checkpoint_stale=True)
        thread["turn_completion"] = dict(row)
        thread["automatic_turn"] = automatic
        policy = notification_policy.decide(thread, owners=owners)
        if (context and context["origin"] == "coordination" and context["owner_thread_id"] == row["thread_id"]
                and policy["needs_user"]):
            # An automatic parent summary of live child needs shares their
            # existing alerts. Distinct provider requests still have their own keys.
            grouped = next((t for t in self.list_work_threads() if t["thread_id"] == row["thread_id"]), {})
            if any(item["thread_id"] != row["thread_id"] for item in grouped.get("attention_items", [])):
                return False
        return thread["attention"] != "archived" and not thread["snoozed"] and policy["notify"]

    def claim_notification(self, completion_id: int) -> bool:
        return self.completion_notification_allowed(completion_id) and self.store.threads.claim_notification(completion_id)

    def snooze_notifications(self, *, include_claimed: bool = False) -> list[dict]:
        return notification_policy.label_standing(self.store,
            [event for event in self.store.threads.snooze_notifications(include_claimed=include_claimed)
             if self.allows_thread(event["thread_id"], cwd=event["cwd"])])

    def claim_snooze_notification(self, notification_id: int) -> bool:
        if type(notification_id) is not int or notification_id <= 0:
            raise CoordinationError("Choose a valid snooze notification.")
        return (any(event["id"] == notification_id for event in self.snooze_notifications())
                and self.store.threads.claim_snooze_notification(notification_id))

    @staticmethod
    def _approval_request(request: dict) -> bool:
        return request["method"] in {
            "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
            "item/permissions/requestApproval",
        }

    @classmethod
    def _input_request(cls, request: dict) -> bool:
        return cls._approval_request(request) or request["method"] in {
            "item/tool/requestUserInput", "mcpServer/elicitation/request",
        }

    def _approval_thread_labels(self, thread_ids: set[str]) -> dict[str, dict]:
        if not thread_ids:
            return {}
        with self.store.reading(), self.store._connection() as db:
            rows = db.execute(
                """SELECT b.thread_id, b.client, b.cwd AS browser_cwd, s.cwd, t.title,
                          o.thread_id AS organized, p.name AS project_name, r.name AS repository_name
                   FROM json_each(?) ids JOIN browser_sessions b ON b.thread_id = ids.value
                   JOIN work_threads t ON t.thread_id = b.thread_id
                   JOIN sessions s ON s.session_id = b.thread_id
                   JOIN work_projects w ON w.id = t.project_id
                   LEFT JOIN thread_organization o ON o.thread_id = b.thread_id
                   LEFT JOIN named_projects p ON p.id = o.project_id
                   LEFT JOIN work_repositories r ON r.id = o.repository_id
                   WHERE t.attention != 'archived' AND
                         (t.attention != 'later' OR t.snoozed_until IS NULL OR t.snoozed_until <= ?)""",
                (json.dumps(list(thread_ids)), self.store.clock()),
            ).fetchall()
            labels = {}
            for row in rows:
                if self.allows_thread(row["thread_id"], cwd=row["browser_cwd"]):
                    association = (row if row["organized"] is not None else
                                   OrganizationStore.projected_association(db, row["thread_id"], row["cwd"]))
                    labels[row["thread_id"]] = {"thread_id": row["thread_id"], "client": row["client"],
                                                "title": row["title"], "project_name": association["project_name"],
                                                "repository_name": association["repository_name"]}
            return labels

    def approval_notifications(self, *, include_claimed: bool = False) -> list[dict]:
        """Include still-pending approvals on fresh streams and reconnects."""
        with self.lock:
            pending = [(key, request, request["params"].get("threadId")) for key, request in self.requests.items()
                       if self._input_request(request) and (include_claimed or not request.get("notification_claimed"))]
        # Database and workspace lookups can take longer than a native input.
        # Recheck identity so replacing, answering or claiming a request during the read takes effect.
        labels = self._approval_thread_labels({thread_id for _, _, thread_id in pending if isinstance(thread_id, str)})
        with self.lock:
            notifications = [{"request_key": key, "status": "approval" if self._approval_request(request) else "question",
                              **labels[thread_id]} for key, request, thread_id in pending
                             if isinstance(thread_id, str) and thread_id in labels and self.requests.get(key) is request
                             and (include_claimed or not request.get("notification_claimed"))]
        # Open blocking asks share the approval alert path: one claim per ask,
        # labelled "Answer needed", scoped to this app's workspace like approvals.
        # A role's ask alerts for its live holder's thread; while the role has no holder it does not alert.
        asks = [ask for ask in self.store.asks.list(status="open", blocking=True)
                if ask["owner_session_id"] and (include_claimed or not ask["notification_claimed"])]
        # An app agent's question is for its supervisor, not the user.
        supervised = self.app_agent_supervisors(ask["owner_session_id"] for ask in asks)
        for ask in asks:
            owner = ask["owner_session_id"]
            try:
                thread = self.store.threads.get(owner, history=False)
                if owner in supervised and not (thread.get("notification_context") or {}).get("silent_requested"):
                    continue
            except CoordinationError:
                continue
            if thread["attention"] != "archived" and not thread["snoozed"] and self.allows_thread(owner, cwd=thread["cwd"], project_cwd=thread.get("project_cwd")):
                notifications.append({"request_key": "ask:" + str(ask["id"]), "thread_id": owner,
                                      "status": "question", "client": thread["client"], "title": thread["title"],
                                      "project_name": thread["project_name"], "repository_name": thread["repository_name"]})
        from .stall_notifications import notifications as stall_notifications
        notifications.extend(stall_notifications(self.store, include_claimed=include_claimed, cwd=self.cwd))
        return self.label_notifications(notifications)

    def claim_approval_notification(self, key: str) -> bool:
        """Atomically claim a live approval across tabs without answering it."""
        if not isinstance(key, str) or not key.strip():
            raise CoordinationError("Choose a valid approval request key.")
        if key.startswith("stall:"):
            from .stall_notifications import claim_notification
            return claim_notification(self.store, key, cwd=self.cwd)
        if key.startswith("ask:"):
            try:
                ask = self.store.asks.get(int(key[4:]))
                owner = ask["owner_session_id"]
                if owner is None:
                    return False
                thread = self.store.threads.get(owner, history=False)
            except (ValueError, CoordinationError):
                return False
            if (thread["attention"] == "archived" or thread["snoozed"] or
                    self.app_agent_supervisors([owner]) and not (thread.get("notification_context") or {}).get("silent_requested")):
                return False
            return self.store.asks.claim_notification(ask["id"])
        with self.lock:
            request = self.requests.get(key)
            if not request or not self._input_request(request) or request.get("notification_claimed"):
                return False
            thread_id = request["params"].get("threadId")
            self._record(thread_id)
            thread = self.store.threads.get(thread_id, history=False)
            if thread["attention"] == "archived" or thread["snoozed"]:
                return False
            request["notification_claimed"] = True
            return True

    def list_workspaces(self) -> list[dict]:
        with self.store.reading(), self.store._connection() as connection:
            known = [row[0] for row in connection.execute(
                "SELECT DISTINCT cwd FROM sessions UNION SELECT root FROM work_projects"
            )]
        return workspace_choices(
            self.cwd or os.getcwd(),
            known,
            workspace=self.cwd,
            extra_workspaces=getattr(self, "extra_workspaces", ()),
        )

    def desktop_projects(self) -> dict:
        """Return the live union of project tabs reported by native windows."""
        with self.lock:
            projects: list[str] = []
            active = ""
            for window in sorted(self.desktop_project_windows.values(), key=lambda item: item["revision"]):
                for path in window["projects"]:
                    if path not in projects:
                        projects.append(path)
                if window["active"] in window["projects"]:
                    active = window["active"]
            if active not in projects:
                active = projects[0] if projects else ""
            return {"projects": projects, "active": active}

    def update_desktop_projects(self, window_id: str, projects: list[str], active: str) -> dict:
        """Replace one native window's project tabs and return their live union."""
        if not isinstance(window_id, str) or not 0 < len(window_id) <= 200:
            raise CoordinationError("Choose a valid desktop window.")
        if not isinstance(projects, list) or len(projects) > 128 or any(
            not isinstance(path, str) or not path for path in projects
        ):
            raise CoordinationError("Desktop projects must be a list of directory paths.")
        projects = list(dict.fromkeys(projects))
        if not isinstance(active, str) or (active and active not in projects):
            raise CoordinationError("The active desktop project must be one of its open tabs.")
        with self.lock:
            self.desktop_project_revision += 1
            if projects:
                self.desktop_project_windows[window_id] = {
                    "projects": projects, "active": active, "revision": self.desktop_project_revision,
                }
            else:
                self.desktop_project_windows.pop(window_id, None)
            return self.desktop_projects()

    def list_sessions(self, *, archived=False) -> list[dict]:
        with self.store.reading(), self.store._connection() as connection:
            rows = connection.execute(
                """SELECT b.* FROM browser_sessions b JOIN work_threads t ON t.thread_id = b.thread_id
                   WHERE (t.attention = 'archived') = ? ORDER BY b.updated_at DESC""",
                (int(archived),),
            ).fetchall()
        with self.lock:
            waiting = {r["params"].get("threadId") for r in self.requests.values()}
            snapshot = [{**dict(row), "status": "needs input" if row["thread_id"] in waiting else
                         "running" if row["thread_id"] in self.active else
                         "idle" if row["thread_id"] in self.loaded else "saved"}
                        for row in rows]
        visible = [item for item in snapshot if self.allows_thread(item["thread_id"], cwd=item["cwd"])]
        for item in visible:
            item["instruction_binding"] = self._binding_summary(item["thread_id"], item.get("instruction_revision"))
        return visible

    def pending_requests(self, thread_id: str) -> list[dict]:
        self._record(thread_id)
        with self.lock:
            return self._public_requests(request for request in self.requests.values()
                                         if request["params"].get("threadId") == thread_id)

    @staticmethod
    def _public_requests(requests):
        return [{k: v for k, v in request.items() if k not in {"id", "notification_claimed"}}
                for request in requests]

    def family_snapshot(self, db=None):
        """Creators, supervision relations and family parents, validated by one aggregate stamp."""
        cache = getattr(self, "family_cache", None)
        if cache is None:
            # Inventory fixtures construct the runtime without its initializer.
            from .family_snapshot import FamilySnapshotCache
            cache = self.family_cache = FamilySnapshotCache(self.store, self.allows_workspace)
        return cache.read(db)

    def _app_agent_creators(self, *, db=None, shared=False) -> dict:
        # Each single-thread display projection (opening a conversation, each
        # completion check on each event stream) needs one creator, but
        # computing them scans every app agent request. Projections may share
        # the read-only result as a thread list build is shared: until this
        # runtime changes a thread or INVENTORY_REUSE_SECONDS pass, and after
        # that from the family snapshot, which one aggregate stamp validates.
        # Decisions such as closing an agent's children always read current creators.
        with self.inventory_lock:
            generation, cached = self.inventory_generation, self.creators_cache
            if shared and cached and cached[0] == generation and time.monotonic() - cached[1] <= INVENTORY_REUSE_SECONDS:
                return cached[2]
        if shared:
            creators = self.family_snapshot(db).creators
        elif db is None:
            with self.store.reading(), self.store._connection() as connection:
                creators = app_agent_creators(connection)
            describe_creators(creators, self.allows_workspace)
        else:
            creators = app_agent_creators(db)
            describe_creators(creators, self.allows_workspace)
        with self.inventory_lock:
            self.creators_cache = (generation, time.monotonic(), creators)
        return creators

    def app_agent_supervisors(self, thread_ids) -> dict[str, str]:
        """Supervisor titles of the app agents among thread_ids, for alert labels.

        This runs on every event-stream poll, so it reads only the named
        threads by index; it never scans every app agent's creation record.
        The rule matches supervision.display_fields: an explicit supervisor,
        else the orchestration creator; a user-supervised agent has none.
        """
        from . import supervision
        ids = {tid for tid in thread_ids if isinstance(tid, str)}
        if not ids:
            return {}
        result = {}
        with self.store.reading(), self.store._connection() as db:
            for tid in ids:
                if supervision.supervised_by_user(db, tid):
                    continue
                supervisor = supervision.override(db, tid)
                if supervisor is None:
                    created = app_agent_creators(db, tid).get(tid)
                    supervisor = created["thread_id"] if created and created["mode"] == "orchestration" else None
                if supervisor and supervisor != tid:
                    row = db.execute("SELECT title FROM work_threads WHERE thread_id = ?", (supervisor,)).fetchone()
                    result[tid] = row["title"] if row else "another agent"
        return result

    def label_notifications(self, events: list[dict]) -> list[dict]:
        """Name an app agent's supervisor in its alert title."""
        supervisors = self.app_agent_supervisors(event.get("thread_id") for event in events)
        for event in events:
            if event.get("thread_id") in supervisors and "title" in event:
                event["title"] = f"{event['title']} · App agent of {supervisors[event['thread_id']]}"
        return notification_policy.label_standing(self.store, events)

    def _thread_runtime_state(self, thread_id):
        with self.lock:
            waiting = {key: r for key, r in self.requests.items() if r["params"].get("threadId") == thread_id}
            health = self.watchdog.snapshot(thread_id) if hasattr(self, "watchdog") else None
            return waiting, thread_id in self.active, thread_id in self.loaded, health

    def work_thread(self, thread_id: str, *, history=True, checkpoint_history=None, _creators=None,
                    _inventory=None, _runtime=None, _relations=None) -> dict:
        """Project one thread; ``checkpoint_history=False`` sends the checkpoint count instead of the list."""
        if (_inventory is None and thread_id.startswith(KIMI_EXTERNAL_PREFIX)
                and not self.store.threads.is_browser_session(thread_id)):
            rows = external_kimi_threads(self.store, self.allows_workspace, native_id=thread_id[len(KIMI_EXTERNAL_PREFIX):])
            if rows:
                return rows[0]
        thread = (self.store.threads.get(thread_id, history=history, checkpoint_history=checkpoint_history)
                  if _inventory is None else _inventory.projected[thread_id])
        if _inventory is None and not self.allows_thread(thread_id, cwd=thread["cwd"], project_cwd=thread.get("project_cwd")):
            raise CoordinationError("Work thread not found in this workspace.")
        if _creators is None or (_relations is None and _inventory is None):
            # One stamp-validated snapshot serves creators and supervision
            # relations; neither needs a whole-table read on a warm open.
            family = self.family_snapshot()
            if _creators is None:
                _creators = family.creators
            if _relations is None and _inventory is None:
                _relations = family.relations
        creators = _creators
        thread["created_by"] = creators.get(thread_id)
        thread["created_by_thread_id"] = thread["created_by"]["thread_id"] if thread["created_by"] else None
        thread["creation_mode"] = thread["created_by"]["mode"] if thread["created_by"] else None
        thread["orchestration_workspaces"] = thread["created_by"]["workspaces"] if thread["created_by"] else []
        related = _relations if _inventory is None else _inventory.supervision
        from .supervision import display_fields
        thread.update(display_fields(thread_id, thread["created_by"], related))
        if _inventory is None:
            from .asks import AskStore
            with self.store.reading(), self.store._connection() as db:
                thread["browser_session"] = db.execute("SELECT thread_id FROM browser_sessions WHERE thread_id = ?", (thread_id,)).fetchone() is not None
                # A detail read can route only to the response owner or the
                # legacy orchestration creator, including a silent prior turn.
                context = thread.get("prior_response", thread).get("notification_context") or {}
                owners = notification_policy.available_owners(
                    db, self.store, candidates=(context.get("owner_thread_id"), thread["created_by_thread_id"]))
                open_ask = AskStore.open_blocking(db, [thread_id]).get(thread_id)
                wake_pause = (db.execute(WAKE_PAUSES + " AND w.thread_id = ?", (thread_id,)).fetchone()
                              if has_table(db, "browser_inbox_wake") else None)
            thread["dispatcher"] = self.dispatch.settings(thread_id)["enabled"] if hasattr(self, "dispatch") else False
            session = self.store.get_session(thread_id)
        else:
            owners = _inventory.notification_owners
            thread["browser_session"] = thread_id in _inventory.browser
            thread["dispatcher"] = thread_id in _inventory.dispatchers
            session = _inventory.sessions[thread_id]
            open_ask = _inventory.blocking_asks.get(thread_id)
            wake_pause = _inventory.wake_pauses.get(thread_id)
        thread["open_ask"] = open_ask
        thread["last_tool"] = session.get("last_tool")
        # This runtime's accounting is authoritative for its turns and precedes
        # the asynchronous database write that a refresh may otherwise read.
        # Entries are replaced, never mutated, so this read needs no lock.
        execution = getattr(self, "execution", None)
        live_wait = execution.turn_waits.get(thread_id) if execution is not None else None
        if (live_wait and live_wait["turn_id"] in {thread.get("turn_id"), self.active.get(thread_id)}
                and isinstance(thread.get("execution"), dict)):
            from .execution_state import turn_wait_fields
            thread["execution"].update(turn_wait_fields(live_wait["turn_id"], live_wait["wait_seconds"],
                                                        live_wait["waiting_since"]))
        if _inventory is None:
            waiting, active, loaded, health = _runtime or self._thread_runtime_state(thread_id)
        else:
            waiting = _inventory.waiting.get(thread_id, {})
            active, loaded = thread_id in _inventory.active, thread_id in _inventory.loaded
            health = _inventory.health.get(thread_id)
        # A live hook heartbeat can precede this runtime's turn notification.
        running = active or (session["turn_active"] and session["presence"] == "online")
        # A provider-native subagent has no session here; its transcript shows whether it works.
        native_subagent = thread.get("native_subagent")
        running = running or bool(native_subagent and native_subagent["state"] == "working"
                                  and thread["attention"] != "archived")
        thread["status"] = ("needs input" if waiting else "running" if running
                            else "idle" if loaded else "saved" if session["presence"] == "offline"
                            else session["presence"])
        response = thread.get("prior_response", thread)
        checkpoint = response["checkpoint"] if not response["checkpoint_stale"] else None
        completion = response["turn_completion"]
        classification = thread["response_classification"]
        handoff = classification["choice"] if classification and classification["status"] == "classified" else None
        checkpoint_input = bool(checkpoint and checkpoint["next_actor"] == "user" and checkpoint["next_action"])
        unhandled_input = checkpoint_input and checkpoint["id"] > thread["handled_checkpoint_id"]
        if (handoff is None and (not classification or classification["status"] != "uncertain")
                and checkpoint and checkpoint["phase"] == "finished" and checkpoint["next_actor"] == "nobody"
                and thread["work_phase"] == "finished" and completion and completion["status"] == "completed"):
            handoff = "done"
        # Input and explicit handoffs are authoritative. A missing, uncertain,
        # or stale classification keeps the response visible for consideration.
        thread["response_state"] = (
            "input" if waiting else "working" if thread["status"] == "running"
            else "input" if checkpoint_input
            else "interrupted" if completion and completion["status"] == "interrupted"
            else "failed" if completion and completion["status"] == "failed" and thread["unhandled_response"]
            else "update" if thread["unhandled_response"] and handoff in {"update", "findings", "done"}
            else "available" if thread["unhandled_response"] and handoff in {"update", "findings", "done"}
            else "action" if handoff == "blocked" or thread["unhandled_response"] and handoff == "review"
            else "reply" if thread["unhandled_response"]
            else "available" if completion or (checkpoint and not thread["turn_key"]) else None)
        # Later preserves placement, but a new result or question can still
        # need attention. A timed deferral suppresses both until its reminder.
        deferred_at = thread.get("deferred_at")
        new_later_activity = (thread["attention"] == "later" and not thread["snoozed"]
                              and deferred_at is not None and (
                                  (completion and completion["completed_at"] > deferred_at)
                                  or (checkpoint and checkpoint["created_at"] > deferred_at)
                                  or any(r.get("received_at", 0) > deferred_at for r in waiting.values())))
        # Acknowledging a saved blocker clears attention without resolving it.
        # Live provider requests stay pending independently of response receipts.
        pending_response = bool(thread["unhandled_response"] or unhandled_input)
        thread["needs_attention"] = ((thread["attention"] == "now" or new_later_activity) and
                                     (thread["snooze_due"] or bool(waiting) or pending_response and
                                      thread["response_state"] in {"input", "action", "reply", "failed", "update"}))
        input_reason = handoff if handoff in {"blocked", "review"} else (
            "review" if thread["work_phase"] in {"investigation", "planning", "validation"} else "blocked")
        thread["attention_reason"] = (
            "blocked" if waiting or thread["response_state"] == "failed"
            else input_reason if thread["response_state"] == "input"
            else handoff or "reply" if thread["response_state"] in {"action", "reply", "update"}
            else "snooze" if thread["snooze_due"] else None)
        # Queue age describes the outstanding request/result, never metadata edits
        # such as reading, renaming, pinning, or a checkpoint heartbeat.
        thread["attention_since"] = thread["attention_key"] = None
        if thread["needs_attention"]:
            if waiting:
                thread["attention_since"] = min(r.get("received_at", thread["created_at"]) for r in waiting.values())
                thread["attention_key"] = "requests:" + ",".join(sorted(waiting))
            elif checkpoint and thread["response_state"] == "input":
                thread["attention_since"] = checkpoint["created_at"]
                thread["attention_key"] = f"checkpoint:{checkpoint['id']}"
            elif thread["snooze_due"]:
                thread["attention_since"] = thread["snoozed_until"]
                thread["attention_key"] = f"snooze:{thread['snoozed_until']}"
            elif completion:
                thread["attention_since"] = max(completion["completed_at"], checkpoint["created_at"] if checkpoint else 0)
                thread["attention_key"] = f"completion:{completion['id']}:checkpoint:{checkpoint['id'] if checkpoint else 0}"
            elif checkpoint:
                thread["attention_since"] = checkpoint["created_at"]
                thread["attention_key"] = f"checkpoint:{checkpoint['id']}"
        thread["can_handle_response"] = (thread["attention"] != "archived" and pending_response
                                         and thread["status"] not in {"running", "needs input"}
                                         and thread["response_state"] in {"input", "action", "reply", "failed", "update"})
        # An open blocking ask is a saved user decision: it needs the user until
        # answered or withdrawn, regardless of reply receipts or classification.
        blocked_on_ask = bool(open_ask and thread["attention"] != "archived" and not thread["snoozed"])
        if blocked_on_ask:
            thread.update(needs_attention=True, attention_reason="blocked", attention_key=f"ask:{open_ask['id']}",
                          attention_since=open_ask["created_at"])
            if thread["status"] != "running":
                thread["response_state"] = "input"
        # Stops wait for the user; a released Stop waits for its supervisor, not the user.
        # Dismiss acknowledges the displayed pause without resuming it; the pause
        # and its queued messages stay visible in the conversation.
        blocked_wake = bool(wake_pause and wake_pause["pause_kind"] not in {"stop", "released"} and wake_pause["pending_action"]
                            and thread["attention"] != "archived" and not thread["snoozed"] and not running
                            and not wake_acknowledged(thread_id, wake_pause))
        if blocked_wake:
            thread.update(needs_attention=True, attention_reason="blocked",
                          response_state="failed" if thread["response_state"] == "failed" else "action",
                          attention_key=wake_attention_key(thread_id, wake_pause),
                          attention_since=wake_pause["paused_at"] or thread["updated_at"],
                          can_handle_response=thread["status"] != "needs input")
        thread.update(wake_fields(wake_pause))
        thread["turn_health"] = health
        policy_thread = {**thread, **response, "automatic_turn": False} if response is not thread else thread
        policy = notification_policy.decide(policy_thread, waiting=bool(waiting) or blocked_on_ask or blocked_wake, owners=owners,
                                            provider_input=bool(waiting))
        if health and health["state"] == "stalled" and not waiting:
            thread.update(status="stalled", response_state="action", needs_attention=thread["attention"] != "archived",
                          attention_reason="blocked", attention_key=f"stall:{health['turn_id']}",
                          can_handle_response=False)
        thread["attention_owner_thread_id"] = policy["owner_thread_id"]
        thread["attention_action"] = ("Approval or answer needed" if waiting else
                                      "Decision needed: " + open_ask["question"] if blocked_on_ask else
                                      "Review the paused inbox: " + str(wake_pause["error"] or "Wake failed") if blocked_wake else
                                      "Review the stalled agent" if health and health["state"] == "stalled" else
                                      checkpoint["next_action"] if checkpoint_input else
                                      "Review the failed agent" if thread["response_state"] == "failed" else "")
        # A thread the user made quiet still surfaces a stall; internal agents
        # keep reporting stalls through their owner and the stall alert.
        if policy["quiet"] and not thread["snooze_due"] and not (thread["quiet"] and thread["status"] == "stalled"):
            thread.update(needs_attention=False, attention_reason=None, attention_key=None, attention_since=None,
                          can_handle_response=False)
        from .stall_notifications import apply_attention
        apply_attention(thread, now=self.store.clock(), waiting=bool(waiting))
        thread["can_read_history"] = bool(thread["browser_session"] or thread["client"] == "codex" or native_subagent)
        # Stale registrations can request an explicit handoff. The action, not
        # inventory projection, verifies native history and process ownership.
        thread["can_resume"] = bool(not thread["browser_session"] and thread["client"] == "codex" and not native_subagent
                                    and (session["presence"] == "offline"
                                         or session["presence"] == "stale" and not session["turn_active"]))
        # Antigravity steering depends on the live runtime (agy acp 1.5+).
        thread["can_steer"] = bool(thread["client"] in {"codex", "claude", "muse"} or (
            thread["client"] == "antigravity" and self.antigravity.steering_supported(thread_id)) or (
            thread["client"] == "kimi" and getattr(self.kimi, "steering_supported", lambda _: False)(thread_id)))
        fork_supported = thread["client"] == "codex" or (thread["client"] == "claude" and thread["browser_session"])
        fork_supported |= thread["client"] == "kimi" and thread["browser_session"] and getattr(self.kimi, "supports_fork", lambda _: False)(thread_id)
        thread["can_fork"] = bool(fork_supported and not native_subagent and thread["attention"] != "archived"
                                  and thread["status"] in {"idle", "saved"}
                                  and (thread["browser_session"] or session["presence"] == "offline"))
        thread["forked_from"] = None
        if thread["forked_from_thread_id"]:
            source_id = thread["forked_from_thread_id"]
            source_title = (self.store.threads.get(source_id)["title"] if _inventory is None
                            else _inventory.titles.get(source_id) or self.store.threads.get(source_id)["title"])
            thread["forked_from"] = {"thread_id": source_id, "title": source_title}
        if _inventory is None:
            with self.store.reading(), self.store._connection() as db:
                thread["forked_sessions"] = [dict(row) for row in db.execute(
                    """SELECT thread_id, title, created_at, forked_from_turn_id FROM work_threads
                       WHERE forked_from_thread_id = ? ORDER BY created_at, thread_id""", (thread_id,))]
        else:
            thread["forked_sessions"] = _inventory.forks[thread_id]
        if history:
            usage = self.store.usage.summary(thread_id)
            # Detail-only, bounded, no-model recovery. Durable notes prevent
            # repeated failed scans after restart; overview and read-only scopes never read logs.
            reading_only = self.store.read_only or getattr(self.store._connection_options, "reading", False)
            if usage["observed_at"] is None and not reading_only and thread_id not in self.usage_recovery_attempts:
                self.usage_recovery_attempts.add(thread_id)
                try:
                    usage = self.store.usage.backfill(thread_id)
                except Exception:
                    # An adapter can be unavailable while plugin versions are
                    # changing; usage must never prevent opening a conversation.
                    pass
            thread["usage"] = usage
            with self.store.reading(), self.store._connection() as db:
                children = db.execute("SELECT DISTINCT d.child_session_id FROM delegations d JOIN work_threads t ON t.thread_id = d.child_session_id WHERE d.parent_session_id = ?", (thread_id,)).fetchall()
            thread["children"] = [self.store.threads.get(row["child_session_id"]) for row in children]
        if hasattr(self, "reviews"):
            self.reviews.project(thread, waiting=bool(waiting) or blocked_on_ask,
                                 inventory=_inventory.reviews if _inventory is not None else None)
        return thread

    def list_work_threads(self, *, archived=False, cards_only=False) -> list[dict]:
        from .thread_inventory import ThreadInventory
        with self.store.reading(), self.store._connection() as db:
            inventory = ThreadInventory(self.store.threads, db, archived=archived, cards_only=cards_only)
            inventory.load_runtime(db)
            if hasattr(self, "reviews"):
                inventory.reviews = self.reviews.inventory(db)
            family = self.family_snapshot(db)
            inventory.creators = family.creators
            inventory.supervision = family.relations
            allowed_groups = set()
            if self.cwd is not None and has_table(db, "named_projects"):
                allowed_groups = {
                    g["id"]
                    for g in db.execute("SELECT id, cwd FROM named_projects")
                    if g["cwd"] is None or self.allows_workspace(g["cwd"])
                }
            def _inventory_row_allowed(row):
                if self.cwd is None or self.allows_workspace(row["cwd"]):
                    return True
                assoc = inventory.associations.get(row["thread_id"])
                return bool(assoc and assoc["project_id"] in allowed_groups)
            # A closed provider subagent is reached through its parent's agent tree.
            subagents = inventory.supervision["native"] if archived else {}
            inventory.projected = {row["thread_id"]: inventory.read(db, row) for row in inventory.rows
                                   if row["thread_id"] not in inventory.delegated and row["thread_id"] not in subagents
                                   and _inventory_row_allowed(row)}
        # One consistent snapshot for the entire list. Taking the shared provider
        # lock for every card can make a single list wait for hundreds of checkpoints.
        with self.lock:
            inventory.active, inventory.loaded = set(self.active), set(self.loaded)
            inventory.waiting = {}
            for key, request in self.requests.items():
                tid = request["params"].get("threadId")
                inventory.waiting.setdefault(tid, {})[key] = request.copy()
            inventory.health = self.watchdog.snapshots() if hasattr(self, "watchdog") else {}
        external = external_kimi_threads(self.store, self.allows_workspace, archived=archived)
        return notification_policy.group_attention(external + [
            self.work_thread(thread_id, history=False, _creators=inventory.creators, _inventory=inventory)
            for thread_id in inventory.projected])

    def work_threads_by_ids(
        self,
        thread_ids,
        *,
        cards_only: bool = True,
        _creators=None,
        _relations=None,
    ) -> dict[str, dict]:
        """Project an explicit set of work threads in one SQLite snapshot and one provider lock scope."""
        from .thread_inventory import ThreadInventory
        unique_ids = [tid for tid in dict.fromkeys(thread_ids) if isinstance(tid, str) and tid]
        if not unique_ids:
            return {}
        with self.store.reading(), self.store._connection() as db:
            inventory = ThreadInventory(self.store.threads, db, cards_only=cards_only, thread_ids=unique_ids)
            inventory.load_runtime(db)
            if hasattr(self, "reviews"):
                inventory.reviews = self.reviews.inventory(db, owners=unique_ids)
            if _creators is None or _relations is None:
                family = self.family_snapshot(db)
                _creators = family.creators if _creators is None else _creators
                _relations = family.relations if _relations is None else _relations
            inventory.creators = _creators
            inventory.supervision = _relations
            allowed_groups = set()
            if self.cwd is not None and has_table(db, "named_projects"):
                allowed_groups = {
                    g["id"]
                    for g in db.execute("SELECT id, cwd FROM named_projects")
                    if g["cwd"] is None or self.allows_workspace(g["cwd"])
                }

            def _inventory_row_allowed(row):
                if self.cwd is None or self.allows_workspace(row["cwd"]):
                    return True
                assoc = inventory.associations.get(row["thread_id"])
                return bool(assoc and assoc["project_id"] in allowed_groups)

            inventory.projected = {
                row["thread_id"]: inventory.read(db, row)
                for row in inventory.rows
                if _inventory_row_allowed(row)
            }
        with self.lock:
            inventory.active, inventory.loaded = set(self.active), set(self.loaded)
            inventory.waiting = {}
            for key, request in self.requests.items():
                tid = request["params"].get("threadId")
                if tid in inventory.projected:
                    inventory.waiting.setdefault(tid, {})[key] = request.copy()
            inventory.health = self.watchdog.snapshots() if hasattr(self, "watchdog") else {}
        return {
            tid: (
                list_card(self.work_thread(tid, history=False, _creators=inventory.creators, _inventory=inventory))
                if cards_only
                else self.work_thread(tid, history=False, _creators=inventory.creators, _inventory=inventory)
            )
            for tid in inventory.projected
        }

    def update_work_thread(self, thread_id: str, body: dict, *, prefer_minimal=False) -> dict:
        with self._thread_lock(thread_id):
            before = self.store.threads.get(thread_id)
            allowed = self.allows_thread(thread_id, cwd=before["cwd"], project_cwd=before.get("project_cwd"))
            if not allowed and isinstance(body.get("project_id"), str):
                with self.store.reading(), self.store._connection() as db:
                    group = db.execute("SELECT cwd FROM named_projects WHERE id = ?", (body["project_id"],)).fetchone()
                allowed = bool(group is not None and (group["cwd"] is None or self.allows_workspace(group["cwd"])))
            if not allowed:
                raise CoordinationError("Work thread not found in this workspace.")
            minimal_receipt = (
                prefer_minimal
                and body.get("seen") is True
                and set(body).issubset({"seen", "seen_checkpoint_id", "seen_completion_id", "auto_handle"})
            )
            result = self._update_work_thread(thread_id, body, minimal_receipt=minimal_receipt)
            changed = {key: {"before": before.get(key), "after": result.get(key)}
                       for key in ("domain", "project_id", "repository_id")
                       if key in body and before.get(key) != result.get(key)}
            if changed:
                record_accepted(self.store, "organization_changed", thread_id, details={"changes": changed})
            if body.get("handled") or ("attention" in body and before["attention"] != result["attention"]):
                record_accepted(self.store, "decision_submitted", thread_id,
                    details={"action": "handled" if body.get("handled") else "placement", "attention": result["attention"]})
            return result

    def _update_work_thread(self, thread_id: str, body: dict, *, minimal_receipt: bool) -> dict:
        if set(body) - {"attention", "title", "domain", "pinned", "quiet", "collapse_background_activity",
                        "seen", "seen_checkpoint_id", "seen_completion_id",
                        "auto_handle", "handled", "handled_checkpoint_id", "handled_completion_id", "handled_attention_key",
                        "repository_id", "project_id", "workspace_project_id", "snoozed_until", "resume_snooze"}:
            raise CoordinationError("Thread update accepts attention, title, domain, pinned, quiet, collapse_background_activity, read and handled markers, snoozed_until, resume_snooze, repository_id, and project_id.")
        associations = {key: body[key] for key in ("repository_id", "project_id") if key in body}
        self.store.threads.organization.validate_assignments(**associations)
        if "attention" in body and not isinstance(body["attention"], str):
            raise CoordinationError("Attention must be now, later, or archived.")
        if "seen" in body and not isinstance(body["seen"], bool):
            raise CoordinationError("Seen must be true or false.")
        if "auto_handle" in body and not isinstance(body["auto_handle"], bool):
            raise CoordinationError("Auto-handle must be true or false.")
        if body.get("auto_handle") and not body.get("seen"):
            raise CoordinationError("Auto-handle requires seen: true.")
        if "handled" in body and not isinstance(body["handled"], bool):
            raise CoordinationError("Handled must be true or false.")
        # Only handling and placement depend on the provider's current state.
        if body.get("handled") or body.get("attention") is not None:
            thread = self.work_thread(thread_id, history=False)
        if body.get("handled") and thread["status"] in {"running", "needs input"}:
            raise BrowserBusyError("Answer or cancel live input and wait for the running turn before dismissing its response.")
        if "pinned" in body and not isinstance(body["pinned"], bool):
            raise CoordinationError("Pinned must be true or false.")
        if "quiet" in body and not isinstance(body["quiet"], bool):
            raise CoordinationError("Quiet must be true or false.")
        if "title" in body:
            self._text(body["title"], "Thread title", 160)
        if body.get("attention") is not None and body["attention"] not in {"now", "later", "archived"}:
            raise CoordinationError("Attention must be now, later, or archived.")
        if body.get("attention") == "archived" and thread["status"] in {"running", "needs input"}:
            raise BrowserBusyError("Stop the running turn before archiving this thread.")
        if body.get("attention") in {"now", "later"} and thread["browser_session"] and self._record(thread_id)["archived"]:
            self.update(thread_id, {"archived": False})
        live_blocked = False
        if body.get("auto_handle"):
            with self.lock:
                waiting_here = any(r["params"].get("threadId") == thread_id for r in self.requests.values())
                active_here = thread_id in self.active
                health = self.watchdog.snapshot(thread_id) if hasattr(self, "watchdog") else None
            live_blocked = bool(waiting_here or active_here or (health and health.get("state") == "stalled"))
        out_receipt: dict[str, Any] = {}
        self.store.threads.update(
            thread_id,
            return_thread=False,
            title=body.get("title"),
            attention=body.get("attention"),
            seen=body.get("seen", False),
            seen_checkpoint_id=body.get("seen_checkpoint_id"),
            seen_completion_id=body.get("seen_completion_id"),
            auto_handle=body.get("auto_handle", False),
            handled=body.get("handled", False),
            handled_checkpoint_id=body.get("handled_checkpoint_id"),
            handled_completion_id=body.get("handled_completion_id"),
            handled_attention_key=body.get("handled_attention_key"),
            _live_blocked=live_blocked,
            out_receipt=out_receipt,
            **({"domain": body["domain"]} if "domain" in body else {}),
            **{key: body[key] for key in ("snoozed_until", "resume_snooze") if key in body},
            **{key: body[key] for key in ("pinned", "quiet", "collapse_background_activity", "workspace_project_id") if key in body},
            **associations,
        )
        if "title" in body or "domain" in body:
            updated_meta = self.store.threads.get(thread_id, history=False)
            self.store.search_store.enqueue_metadata(
                thread_id,
                title=updated_meta.get("title") or "",
                domain=updated_meta.get("domain") or "",
                body=updated_meta.get("original_request") or "",
            )
        self._publish("browser/changed", {"threadId": thread_id})
        if minimal_receipt:
            return {"seen": True, "auto_handled": bool(out_receipt.get("auto_handled"))} if "auto_handle" in body else {"seen": True}
        return self.work_thread(thread_id)

    def close_work_thread(self, thread_id: str, *, stop_timeout: float = 10) -> dict:
        """Stop owned execution, or hide an externally owned conversation.

        The persisted `archived` value remains the compatibility representation
        of Closed. A closed thread is retained, not marked task-complete.
        """
        self.reviews.cancel(thread_id, reason="The conversation was closed.")
        with self._thread_lock(thread_id):
            self._await_persistence(thread_id)
            thread = self.work_thread(thread_id)
            external = False
            if thread["browser_session"]:
                record = self._record(thread_id)
                self.queue.pause(thread_id, "The thread closed. Reopen it to resume queued messages.")
                with self.lock:
                    running = thread_id in self.active
                if running:
                    self.interrupt(thread_id)
                    with self.changed:
                        if not self.changed.wait_for(lambda: thread_id not in self.active, timeout=stop_timeout):
                            raise BrowserBusyError("The turn is still stopping. Retry Close when it has stopped.")
                    self._await_persistence(thread_id)
                if not record["archived"]:
                    # Codex archives the rollout and unloads this thread; the
                    # shared app-server stays available to other conversations.
                    self._archive_provider_thread(thread_id)
                    with self.store._connection() as db:
                        db.execute("UPDATE browser_sessions SET archived = 1 WHERE thread_id = ?", (thread_id,))
                with self.lock:
                    self._save_history(thread_id)
                    self.loaded.discard(thread_id)
                    self.active.pop(thread_id, None)
                    self.requests = {k: v for k, v in self.requests.items() if v["params"].get("threadId") != thread_id}
            else:
                session = self.store.get_session(thread_id)
                # A provider's own subagent is never this runtime's process to stop.
                external = self.native_subagents.record(thread_id) is not None or is_external_codex_session(session)
                if not external:
                    stop_terminal_session(session)
                if thread["turn_active"] and not external:
                    self.store.threads.finish_turn(thread_id, turn_id=thread["turn_id"], status="interrupted")
            if external:
                # This runtime does not own the provider's execution. Preserve
                # live activity and reservations, and do not invent a completion.
                self.store.disable_wake(thread_id)
                self.store.threads.update(thread_id, attention="archived")
            else:
                from .thread_control import finish_close
                finish_close(self.store, thread_id)
            # A thread's provider subagents close with it.
            self.native_subagents.close_children(thread_id)
            self._publish("browser/changed", {"threadId": thread_id})
            closed = self.work_thread(thread_id)
            if external:
                closed["close_notice"] = ("Subagent closed in Ribbon Field. Its provider decides when it stops."
                                          if closed.get("native_subagent") else
                                          "Thread closed in Ribbon Field. Work may continue in Codex.")
            return closed

    def _native_subagents_changed(self, parents) -> None:
        """Tell open interfaces which families gained, lost or changed a provider subagent."""
        self.inventory_changed()
        for thread_id in parents[:NATIVE_SUBAGENT_ANNOUNCEMENTS]:
            self._publish("browser/changed", {"threadId": thread_id})

    def synchronize_native_subagents(self, thread_id: str, *, immediate=False) -> None:
        """Record one family's provider subagents on the external-history worker.

        Requests in quick succession share one reading unless ``immediate``.
        """
        def run():
            self.native_subagents.synchronize_family(thread_id, immediate=immediate)
        with self.lock:
            if self.closed:
                return
            try:
                self.external_history_reader.submit(run)
            except RuntimeError:
                pass  # The worker has shut down with the runtime.

    def reopen_work_thread(self, thread_id: str) -> dict:
        with self._thread_lock(thread_id):
            thread = self.work_thread(thread_id)
            if thread["attention"] != "archived":
                return thread
            if thread["browser_session"] and self._record(thread_id)["archived"]:
                self.update(thread_id, {"archived": False})
            else:
                self.store.threads.update(thread_id, attention="now")
            self._publish("browser/changed", {"threadId": thread_id})
            return self.work_thread(thread_id)

    def checkpoint_work_thread(self, thread_id: str, body: dict) -> dict:
        self.work_thread(thread_id)
        self.store.threads.checkpoint(thread_id, body, author="user")
        self.store.threads.update(thread_id, seen=True)
        self._publish("browser/changed", {"threadId": thread_id})
        return self.work_thread(thread_id)

    def link_work_thread(self, thread_id: str, body: dict) -> dict:
        self.work_thread(thread_id)
        if set(body) == {"remove"}:
            if type(body["remove"]) is not int:
                raise CoordinationError("Choose a link to remove.")
            self.store.threads.remove_link(thread_id, body["remove"])
        else:
            self.store.threads.add_link(thread_id, body)
        self._publish("browser/changed", {"threadId": thread_id})
        return self.work_thread(thread_id)

    def _adopt_kimi(self, external):
        thread_id, native_id, cwd = external["thread_id"], external["native_id"], external["cwd"]
        from .kimi_config import kimi_home
        import fcntl
        import socket
        owner = kimi_home() / "locks/sessions" / (native_id + ".lock")
        reservations = self.store.database_path.parent / "providers/kimi/adoptions"
        reservations.mkdir(parents=True, exist_ok=True)
        with (reservations / native_id).open("ab") as reservation:
            try:
                fcntl.flock(reservation, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise BrowserBusyError("A coordinator is already adopting the native Kimi session.") from None
            if owner.exists():
                raise BrowserBusyError("The native Kimi session has an execution owner.")
            history = read_kimi_external(external)
            if any(turn.get("status") == "inProgress" for turn in history["turns"]):
                raise BrowserBusyError("The native Kimi session has an unsettled turn.")
            with self.store._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT thread_id,cwd FROM kimi_sessions WHERE native_id=?", (native_id,)).fetchone()
                if row and (row["thread_id"] != thread_id or row["cwd"] != cwd or
                            db.execute("SELECT 1 FROM browser_sessions WHERE thread_id=?", (thread_id,)).fetchone()):
                    raise BrowserBusyError("The native Kimi session already has an execution owner.")
                db.execute("INSERT OR IGNORE INTO kimi_sessions(thread_id,native_id,cwd) VALUES(?,?,?)", (thread_id, native_id, cwd))
            try:
                connection = self.kimi._connection(thread_id, self.kimi._options({"cwd": cwd}), repair=True)
                if owner.exists():
                    with owner.open("rb") as source:
                        holder = json.loads(source.read(8192))
                    pid = getattr(connection.process, "pid", None)
                    if not pid or holder.get("pid") != pid or holder.get("hostname") != socket.gethostname():
                        raise BrowserBusyError("A native Kimi process acquired the session during adoption.")
                # Re-read after native load to include appends made up to ownership transfer.
                native = read_kimi_external(external)
                if any(turn.get("status") == "inProgress" for turn in native["turns"]):
                    raise BrowserBusyError("The native Kimi session changed during adoption.")
                history = native if native["turns"] else self.kimi._history(thread_id)
                plan = self.store.transcripts.prepare_turns_write(thread_id, history)
                now = self.store.clock()
                with self.store._connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    with self.store.sharing_transaction(db):
                        self.store.register(session_id=thread_id, client="kimi", cwd=cwd, name=external["title"])
                    model, effort = self.kimi.settings[thread_id]
                    db.execute("""INSERT INTO browser_sessions(thread_id,cwd,name,client,model,effort,created_at,updated_at)
                        VALUES(?,?,?,'kimi',?,?,?,?)""", (thread_id, cwd, external["title"], model, effort, now, now))
                    self.store.transcripts.commit_turns_index(db, plan)
            except Exception:
                self.kimi._shutdown(thread_id)
                with self.store._connection() as db:
                    db.execute("DELETE FROM kimi_sessions WHERE thread_id=? AND native_id=?", (thread_id, native_id))
                raise
            self.store.transcripts.finalize_turns_commit(plan)
        with self.lock:
            self.histories[thread_id] = copy.deepcopy(history)
            self.loaded.add(thread_id)
            self.loaded_clients[thread_id] = "kimi"
        self._publish("browser/changed", {"threadId": thread_id})
        return self.work_thread(thread_id)

    def resume_work_thread(self, thread_id: str) -> dict:
        with self._thread_lock(thread_id):
            thread = self.work_thread(thread_id)
            if not thread["can_resume"] or thread["attention"] == "archived":
                raise CoordinationError("Reopen the thread and close its terminal session before continuing in the browser.")
            if thread["client"] == "kimi" and thread.get("native_id"):
                return self._adopt_kimi(thread)
            previous = self.store.get_session(thread_id)
            if previous["presence"] not in {"offline", "stale"} or previous["turn_active"]:
                raise BrowserBusyError("The conversation is active outside Ribbon Field. Exit it there before continuing.")
            recovering = previous["presence"] == "stale"
            # Stage complete history before publishing browser ownership. A
            # failed native read leaves the original external thread intact.
            native = self._stored_thread(thread_id)
            if recovering:
                latest = (native.get("turns") or [{}])[-1]
                if native.get("status", {}).get("type") not in {"idle", "notLoaded"} or latest.get("status") == "inProgress":
                    raise BrowserBusyError("The external conversation is still running or its execution state is unknown.")
                verify_terminal_handoff(previous, minimum_idle_seconds=self.store.stale_after_seconds)
            record = {"thread_id": thread_id, "cwd": thread["cwd"], "name": thread["title"]}
            result = self._resume_provider_thread(self.rpc, thread_id, record)
            try:
                if recovering:
                    process = getattr(self.rpc, "process", None)
                    verify_terminal_handoff(previous, permitted_owner=process.pid if process else None,
                                            minimum_idle_seconds=self.store.stale_after_seconds)
                history = {**native, **{key: value for key, value in result["thread"].items() if key != "turns"}}
                restore_timing(self.store, history)
                if isinstance(history.get("turns"), list):
                    history["turns"] = [self.store.transcripts._retained(thread_id, turn, reading=False)
                                        for turn in history["turns"]]
                plan = self.store.transcripts.prepare_turns_write(thread_id, history)
                # No database writer lock spans a provider request. Recheck the
                # registration and publish ownership, registration and history
                # together so even a concurrent reader sees a complete thread.
                with self.store._connection() as db:
                    db.execute("PRAGMA synchronous=FULL")
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT * FROM sessions WHERE session_id = ?", (thread_id,)).fetchone()
                    current = self.store._row_to_session(row)
                    if any(current[key] != previous[key] for key in
                           ("started_at", "last_seen_at", "ended_at", "turn_active", "write_scope")):
                        raise BrowserBusyError("The external conversation changed during handoff. Retry after it exits.")
                    now = self.store.clock()
                    tier = result.get("serviceTier")
                    db.execute("""INSERT INTO browser_sessions
                        (thread_id, cwd, name, model, effort, service_tier, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (thread_id, thread["cwd"], thread["title"], result.get("model"), result.get("reasoningEffort"),
                         "fast" if tier == "priority" else tier, now, now))
                    self.store.transcripts.commit_turns_index(db, plan)
                    db.execute("UPDATE sessions SET name = ?, last_seen_at = ?, ended_at = NULL WHERE session_id = ?",
                               (thread["title"], now, thread_id))
                self.store.transcripts.finalize_turns_commit(plan)
            except Exception:
                # Drop only this connection's idle subscription, never archive
                # or stop a conversation that may have acquired another owner.
                try:
                    self.rpc.request("thread/unsubscribe", {"threadId": thread_id})
                except Exception:
                    logging.getLogger(__name__).warning("Could not detach rejected handoff for %s", thread_id)
                raise
            with self.lock:
                self.loaded.add(thread_id)
                self.loaded_clients[thread_id] = "codex"
                self.histories[thread_id] = copy.deepcopy(history)
            # Native settings are already saved. Permission observations are
            # best-effort telemetry and must not strand a completed handoff.
            try:
                self._capture_settings(thread_id, result)
            except Exception:
                logging.getLogger(__name__).warning("Could not record handoff settings observation for %s", thread_id)
            self._publish("browser/changed", {"threadId": thread_id})
            return self.work_thread(thread_id)

    def fork_work_thread(self, thread_id: str) -> dict:
        with self._thread_lock(thread_id):
            source = self.work_thread(thread_id)
            if source["client"] == "claude":
                self._await_persistence(thread_id)
                source = self.work_thread(thread_id)
            with self.lock:
                completion_pending = source["status"] == "running" and thread_id not in self.active
            if completion_pending:
                self._await_persistence(thread_id)
                source = self.work_thread(thread_id)
            if source["status"] in {"running", "needs input"}:
                raise BrowserBusyError("Wait for the running turn and pending input to finish before forking.")
            if not source["can_fork"]:
                raise CoordinationError("This thread does not offer an idle native fork.")
            # Read without resuming or taking ownership of the source. Also check
            # native state, which may have advanced since our last notification.
            original = self._read_thread(thread_id)
            turns = original.get("turns", [])
            latest = turns[-1] if turns else {}
            if original.get("status", {}).get("type") == "active" or latest.get("status") == "inProgress":
                raise BrowserBusyError("Wait for the running turn to finish before forking.")
            name = "Fork of " + source["title"][:152]
            record = {"client": source["client"], "cwd": source["cwd"], "name": name, "yolo": False}
            if source["browser_session"]:
                settings = self._record(thread_id)
                record.update({key: settings[key] for key in ("model", "effort", "yolo", "service_tier", "permission_mode")})
            binding = instruction_bindings.load(self.store, thread_id)
            params = {"threadId": thread_id, **self._options(record, binding=binding)}
            if latest.get("id"):
                params["lastTurnId"] = latest["id"]
            baseline = None
            if source["client"] == "codex":
                try:
                    # Freeze *raw* native counters before the fork. A parent's
                    # later total is never a valid child baseline, and nested
                    # forks inherit the full raw ancestry, not adjusted totals.
                    # The native turn can already be idle while its last usage
                    # event is queued behind SQLite contention. Freeze only
                    # after prior bookkeeping drains; a stale immutable baseline
                    # would charge inherited tokens to the child. If the bounded
                    # wait expires, leave it unknown for native-prefix recovery.
                    if self.persistence.flush(timeout=1, key=thread_id):
                        self.store.usage.backfill(thread_id)
                        with self.lock:
                            # Do not wait holding the event lock: a worker may
                            # need it to publish its durable usage notification.
                            # Newly queued work during backfill also fails closed.
                            if self.persistence.flush(timeout=0, key=thread_id):
                                baseline = self.store.usage.raw_snapshot(thread_id, provider="codex", native_id=thread_id)
                except Exception:
                    pass
            rpc = self._rpc(thread_id)
            result = rpc.request("thread/fork", {**params, "excludeTurns": True} if source["client"] == "codex" else params)
            child_id = result["thread"]["id"]
            # thread.sessionId may identify the shared Codex tree root. Only the
            # new thread.id is an independent Agent Coord checkpoint identity.
            self.store.register(session_id=child_id, client=source["client"], cwd=record["cwd"], name=name)
            self.store.threads.record_fork(child_id, source, turn_id=latest.get("id"))
            if source["client"] == "codex":
                try:
                    self.store.usage.set_baseline(child_id, provider="codex", native_id=child_id, totals=baseline)
                except Exception:
                    # Lineage itself makes absent baseline fail closed.
                    pass
            with self.store._connection() as db:
                now = self.store.clock()
                db.execute("""INSERT INTO browser_sessions
                              (thread_id, cwd, name, model, effort, yolo, created_at, updated_at, client, service_tier, permission_mode)
                              VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                           (child_id, record["cwd"], name, result.get("model") or record.get("model"),
                            result.get("reasoningEffort", record.get("effort")), int(record["yolo"]), now, now, source["client"],
                            result.get("serviceTier") or record.get("service_tier"), selected_mode(record)))
                instruction_bindings.copy_to_fork(db, self.store, thread_id, child_id, now)
            self._capture_settings(child_id, result)
            forked = result["thread"]
            if source["client"] == "codex" and not forked.get("turns"):
                try:
                    forked = self._query_history(rpc, child_id)
                except CoordinationError:
                    # The fork exists. Its first open reads the turns again.
                    logging.getLogger(__name__).warning("Could not read the turns of new fork %s", child_id, exc_info=True)
            self._remember_thread(forked)
            self.store.end_session(child_id)
            # Leave the fork saved locally. Opening/sending uses read() to resume
            # with the fork hook identity before any turn. A failed resume
            # can be retried by opening the same child, without forking again.
            self._publish("browser/changed", {"threadId": child_id})
            return self.work_thread(child_id)

    def models(self, client: str = "codex") -> list[dict]:
        models, cursor = [], None
        while True:
            result = self._provider(client).request("model/list", {"limit": 100, **({"cursor": cursor} if cursor else {})})
            models.extend(result["data"])
            cursor = result.get("nextCursor")
            if not cursor:
                with self.lock:
                    self.model_catalogs[client] = copy.deepcopy(models)
                return models

    def cached_models(self, client: str = "codex") -> list[dict] | None:
        """Return already-loaded model metadata from memory without spawning or calling a provider."""
        try:
            provider = self._provider(client)
        except CoordinationError:
            return None
        if client == "kimi" and hasattr(provider, "cached_models"):
            return provider.cached_models()
        with self.lock:
            cached = self.model_catalogs.get(client)
            if cached is not None:
                return copy.deepcopy(cached)
        provider_catalog = getattr(provider, "catalog", None)
        if isinstance(provider_catalog, list) and provider_catalog:
            copied = copy.deepcopy(provider_catalog)
            with self.lock:
                self.model_catalogs[client] = copy.deepcopy(copied)
            return copied
        return None

    def _options(self, record: dict, *, binding=None) -> dict:
        # A creation or fork supplies its prepared binding before the thread
        # has an identity; every later open loads the pinned revision.
        binding = binding if binding is not None else instruction_bindings.load(self.store, record.get("thread_id"))
        options: dict = {
            "cwd": record["cwd"], **self._permission_options(record),
            "config": {"sandbox_workspace_write.writable_roots": [str(self.store.database_path.parent)]},
            "developerInstructions": instruction_bindings.compose(self.store, record.get("thread_id"), binding),
        }
        if binding is not None and record.get("client", "codex") != "codex":
            # Adapter-only fields; the Codex app server receives the composed text alone.
            options["instructionRevision"] = binding.revision
            if binding.primary_agent:
                options["primaryAgent"] = binding.primary_agent
        if "permissions" in options:
            # A named native profile owns its filesystem/network rules.
            options["config"].pop("sandbox_workspace_write.writable_roots", None)
        if record.get("model"):
            options["model"] = record["model"]
        if record.get("effort"):
            options["config"]["model_reasoning_effort"] = record["effort"]
        if record.get("service_tier") and record.get("client", "codex") == "codex":
            options["serviceTier"] = record["service_tier"]
        return options

    def _capture_settings(self, thread_id: str, result: dict) -> None:
        """Save resolved defaults from Codex, including when reopening old sessions."""
        record = self._record(thread_id)
        if record["client"] == "codex":
            record["permission_mode_effective"] = codex_effective_mode(result, record["permission_mode"])
        self.execution.observe_permissions(thread_id, record)
        model = result.get("model") or record["model"]
        effort = result.get("reasoningEffort", record["effort"])
        if model and effort is None and record["client"] == "codex":
            selected = next((m for m in self.models(record["client"]) if m["model"] == model), {})
            effort = selected.get("defaultReasoningEffort")
        tier = result.get("serviceTier") or record["service_tier"]
        if tier == "priority":
            tier = "fast"
        with self.store._connection() as db:
            db.execute("UPDATE browser_sessions SET model = ?, effort = ?, service_tier = ? WHERE thread_id = ?",
                       (model, effort, tier, thread_id))
            turn = db.execute("SELECT turn_id FROM work_threads WHERE thread_id = ?", (thread_id,)).fetchone()
        if turn is not None:
            # A resumed thread's settings do not reconstruct its lost pending
            # request map. An unfinished historical turn remains uncertain.
            self.execution.capture(thread_id, turn_id=turn["turn_id"], source="settings_observation",
                                   state=None if thread_id in self.active or not turn["turn_id"] else "unknown")

    def _validate_service_tier(self, tier, client: str, model: str | None = None) -> None:
        if tier is not None and (not isinstance(tier, str) or tier not in {"default", "fast", "ultrafast"}):
            raise CoordinationError("Service tier must be default, fast, or ultrafast.")
        if tier is not None and client != "codex":
            raise CoordinationError("Speed modes are only available for Codex sessions.")
        if tier in {"fast", "ultrafast"}:
            models = self.models(client)
            selected = next((item for item in models if item["model"] == model), None)
            if selected is None and model is None:
                selected = next((item for item in models if item.get("isDefault")), None)
            selected = selected or {}
            tiers = selected.get("serviceTiers")
            speeds = selected.get("additionalSpeedTiers")
            # Older Codex catalogs predate tier metadata. Fast is compatible
            # with those versions; Ultrafast requires explicit availability.
            if tiers is not None or speeds is not None or tier == "ultrafast":
                available = {item["id"] for item in tiers or []} | set(speeds or [])
                if tier not in available and not (tier == "fast" and "priority" in available):
                    raise CoordinationError(f"Codex does not advertise {tier} mode for this model and account. "
                                            "Choose an eligible model/account or turn speed mode off.")

    def _validate_settings(self, model: str | None, effort: str | None, client: str = "codex") -> dict:
        def model_key(value):
            # Claude's catalog reflects the initializing session's context
            # selection (e.g. fable vs fable[1m]). Other sessions can refresh
            # that shared catalog after the browser has loaded its choices.
            return value.removesuffix("[1m]") if client == "claude" and isinstance(value, str) else value

        selected = next((m for m in self.models(client) if model_key(m["model"]) == model_key(model)), None)
        if not selected:
            raise CoordinationError("Choose an available model. Use /model to list models.")
        self._validate_effort(selected, effort)
        return selected

    @staticmethod
    def _validate_effort(selected: dict, effort: str | None) -> None:
        supported = [e["reasoningEffort"] for e in selected.get("supportedReasoningEfforts", [])]
        if effort is not None and effort not in supported:
            raise CoordinationError("Reasoning effort is not supported by this model. Available: " + ", ".join(supported))

    def _change_settings(self, thread_id: str, body: dict, *, reconciled_session: dict | None = None,
                         validate_only: bool = False) -> dict:
        """Change saved session settings; ``validate_only`` checks the change without saving it."""
        # send() already reconciles provider turn state under this thread's lock.
        if not validate_only:
            self._await_persistence(thread_id)
        record = reconciled_session if reconciled_session is not None else self._record(thread_id)
        if reconciled_session is None and not validate_only:
            with self.lock:
                active = thread_id in self.active
            if active:
                # Recover a missed completion before rejecting a setting change.
                # An idle selection never requires a complete provider transcript.
                record = self.read(thread_id)["session"]
        if self.store.threads.is_archived(thread_id):
            raise CoordinationError("Restore this session before changing its settings.")
        if not validate_only:
            with self.lock:
                if thread_id in self.active:
                    raise BrowserBusyError("Wait for the running turn to finish before changing settings.")
        mode = requested_mode(record["client"], body, record)
        if "permission_mode" in body:
            validate_mode(mode, self.permission_modes(record["client"], record["cwd"]))
        yolo = is_legacy_yolo(record["client"], mode)
        tier = record["service_tier"]
        if "service_tier" in body:
            tier = body["service_tier"]
            # An explicit reset must override the provider's previous turn tier.
            tier = tier or "default"
        model, effort = record["model"], record["effort"]
        if "model" in body or "effort" in body:
            model = self._text(body.get("model", model), "Model", 200)
            selected = self._validate_settings(model, None, record["client"])
            supported = [e["reasoningEffort"] for e in selected.get("supportedReasoningEfforts", [])]
            effort = body.get("effort", effort)
            if "effort" in body:
                effort = self._text(effort, "Reasoning effort", 40)
            elif effort not in supported:
                effort = selected.get("defaultReasoningEffort")
            self._validate_effort(selected, effort)
        if "service_tier" in body or ("model" in body and tier in {"fast", "ultrafast"}):
            self._validate_service_tier(body["service_tier"] if "service_tier" in body else tier,
                                        record["client"], model)
        if validate_only:
            return record
        if record["client"] == "kimi":
            desired = {**record, "permission_mode": mode, "model": model, "effort": effort, "yolo": yolo}
            self.kimi.apply_settings(thread_id, self._options(record), self._options(desired))
        with self.store._connection() as db:
            db.execute("UPDATE browser_sessions SET model = ?, effort = ?, yolo = ?, service_tier = ?, permission_mode = ?, updated_at = ? WHERE thread_id = ?",
                       (model, effort, int(yolo), tier, mode, time.time(), thread_id))
        self._publish("browser/changed", {"threadId": thread_id})
        return self._record(thread_id)

    def _change_directory(self, thread_id: str, argument: str, *, validate_only: bool = False) -> dict:
        """Change the working directory; ``validate_only`` checks the change without saving it."""
        record = self._record(thread_id)
        if not validate_only:
            with self.lock:
                if thread_id in self.active:
                    raise BrowserBusyError("Wait for the running turn to finish before changing directories.")
        try:
            # Accept a pasted path with spaces as well as a quoted shell path.
            if argument.startswith(("'", '"')):
                paths = shlex.split(argument)
                if len(paths) != 1:
                    raise ValueError("Choose one directory.")
                argument = paths[0]
            if not argument or "\0" in argument:
                raise ValueError("Empty or invalid directory.")
            path = Path(argument).expanduser()
            directory = str((Path(record["cwd"]) / path).resolve())
            valid = Path(directory).is_dir() and self.allows_workspace(directory)
        except (OSError, RuntimeError, ValueError) as exc:
            raise CoordinationError("Use /cd <directory>, with matching quotes around quoted paths.") from exc
        if not valid:
            raise CoordinationError("Choose an existing directory within this UI's workspace.")
        if record["client"] in {"kimi", "muse"} and directory != record["cwd"]:
            raise CoordinationError(record["client"].capitalize() + " sessions keep their original workspace. Start a new session in the new directory.")
        if directory != record["cwd"]:
            instruction_bindings.verify_move(instruction_bindings.load(self.store, thread_id), directory, self.store)
        if validate_only:
            return record
        with self.store._connection() as db:
            db.execute("UPDATE browser_sessions SET cwd = ?, updated_at = ? WHERE thread_id = ?",
                       (directory, time.time(), thread_id))
            db.execute("UPDATE sessions SET cwd = ? WHERE session_id = ?", (directory, thread_id))
        self._publish("browser/changed", {"threadId": thread_id})
        return self._record(thread_id)

    def _compact(self, thread_id, command, record, source_window):
        client = record["client"]
        if client == "codex" and command != "/compact":
            raise BrowserNotSubmittedError("Codex accepts /compact without instructions.")
        # Native compaction is a command. Keep dispatch context, mentions and
        # pending peer messages for the next ordinary input.
        with self.lock:
            if thread_id in self.active:
                raise BrowserBusyError("Wait for the active turn to finish, or stop it before compacting.")
        if not self.store.threads.get(thread_id, history=False).get("turn_id"):
            if not self.read(thread_id)["thread"].get("turns"):
                raise BrowserNotSubmittedError("Send a message before compacting this conversation.")
        params = {"threadId": thread_id}
        if client != "codex":
            params.update(cwd=record["cwd"], model=record["model"], effort=record["effort"],
                          input=[{"type": "text", "text": command}], **self._permission_options(record, turn=True))
        # Muse compaction ends with a compaction item, not a turn; the provider
        # reports its end. Until then input is held, as for Codex's native turn.
        item_settled = client == "muse" and hasattr(self._rpc(thread_id), "compaction_settled")
        with self.lock:
            if thread_id in self.active:
                raise BrowserBusyError("Wait for the active turn to finish, or stop it before compacting.")
            if client == "codex" or item_settled:
                self.active[thread_id] = None
            if item_settled:
                self.provider_compactions.add(thread_id)
            self.starting_notification_context[thread_id] = {"origin": "user", "owner_thread_id": thread_id}
        try:
            with self.navigation.sending(thread_id, source_window):
                result = self._rpc(thread_id).request("thread/compact/start", params)
        except Exception as error:
            with self.lock:
                if self.active.get(thread_id) is None:
                    self.active.pop(thread_id, None)
                self.provider_compactions.discard(thread_id)
            if isinstance(error, ProviderCommandRejected):
                raise BrowserNotSubmittedError(str(error)) from error
            raise
        else:
            if item_settled and not (isinstance(result, dict) and result.get("pending")):
                if self._release_compaction_hold(thread_id):
                    self.queue.wake()
            elif item_settled:
                self._publish("browser/changed", {"threadId": thread_id})
        finally:
            with self.lock:
                self.starting_notification_context.pop(thread_id, None)
        # Codex acknowledges with {}. Its asynchronous turn/started and
        # turn/completed notifications own the native identity and timeline.
        return {"command": {"name": "/compact", "message": "Compaction requested."}, "session": record}

    def _command(self, thread_id: str, message: str, *, reconciled_session: dict | None = None,
                 validate_only: bool = False) -> dict | None:
        """Run a runtime command; ``validate_only`` rejects an invalid change without making it."""
        parts = message.split()
        command = parts[0].lower()
        if command not in {"/cd", "/permissions", "/yolo", "/model", "/effort", "/help", "/fast", "/ultrafast", "/utrafast"}:
            return None
        client = self._record(thread_id)["client"]
        default_permissions = {"claude": "Claude Code configured permissions with tool approval prompts",
                               "antigravity": "Antigravity native permissions with tool approval prompts",
                               "kimi": "Kimi native permissions with tool approval prompts",
                               "muse": "Muse sandboxing with tool approval prompts"}.get(
                                   client, "workspace access with approval prompts")
        if command == "/help":
            reply = ("Commands: /cd [directory], /model [model-id] [effort], /effort [level], "
                     "/permissions [mode-id], /yolo, /help. Changes apply to your next message. "
                     "Use /cd with a relative, absolute, or ~ path. "
                     "Permissions: default uses " + default_permissions + "; "
                     "yolo selects the provider's legacy broad-access mode; native confirmations, rules and questions may still apply. "
                     "In the UI, /fork opens a new thread from an idle Codex or Claude conversation; "
                     "/close stops and closes the current thread, keeping its history.")
            if (reconciled_session or self._record(thread_id)).get("supports_compaction") is not False:
                usage = "/compact" if client == "codex" else "/compact [instructions]"
                reply += f" Use {usage} to summarize earlier conversation context."
            if client == "codex":
                reply += " Speed: /fast [on|off|status], /ultrafast [on|off|status] (alias /utrafast). Without arguments, toggle the mode."
        elif command in {"/fast", "/ultrafast", "/utrafast"}:
            if client != "codex":
                raise CoordinationError("Speed modes are only available for Codex sessions.")
            if len(parts) > 2 or (len(parts) == 2 and parts[1].lower() not in {"on", "off", "status"}):
                raise CoordinationError(f"Use {command} [on|off|status].")
            record = self._record(thread_id)
            target = "fast" if command == "/fast" else "ultrafast"
            action = parts[1].lower() if len(parts) == 2 else "toggle"
            if action != "status":
                tier = "default" if action == "off" or (action == "toggle" and record["service_tier"] == target) else target
                record = self._change_settings(thread_id, {"service_tier": tier}, reconciled_session=reconciled_session,
                                               validate_only=validate_only)
            reply = "Codex speed: " + (record["service_tier"] or "configured default") + ". Changes apply to your next message."
        elif command == "/cd":
            argument = message[len(parts[0]):].strip()
            record = (self._change_directory(thread_id, argument, validate_only=validate_only) if argument
                      else self._record(thread_id))
            reply = "Working directory: " + record["cwd"] + ". Use /cd <directory> to change it."
        elif command in {"/permissions", "/yolo"}:
            if command == "/yolo":
                if len(parts) != 1:
                    raise CoordinationError("Use /yolo without arguments. Use /permissions default to turn it off.")
                parts = ["/permissions", "yolo"]
            if len(parts) > 2:
                raise CoordinationError("Use /permissions [mode-id].")
            record = self._record(thread_id)
            if len(parts) == 2:
                value = parts[1]
                body = ({"yolo": value.lower() == "yolo"} if value.lower() in {"default", "yolo"}
                        else {"permission_mode": value})
                record = self._change_settings(thread_id, body, reconciled_session=reconciled_session,
                                               validate_only=validate_only)
            mode = record["permission_mode"]
            reply = "Permissions: " + mode + ". Changes apply to your next message; native confirmations and rules still apply."
            if len(parts) == 1:
                reply += " Available modes: " + ", ".join(entry["id"] for entry in self.permission_modes(client, record["cwd"])) + "."
        elif len(parts) == 1:
            record = self._record(thread_id)
            models = self.models(record["client"])
            if command == "/model":
                reply = "Current model: " + (record["model"] or record["client"].capitalize() + " default") + ". Available: " + ", ".join(m["model"] for m in models) + ". Use /model <model-id> [effort]."
            else:
                selected = next((m for m in models if m["model"] == record["model"]), {})
                reply = "Current effort: " + (record["effort"] or "Model default") + ". Available: " + ", ".join(e["reasoningEffort"] for e in selected.get("supportedReasoningEfforts", [])) + ". Use /effort <level>."
        else:
            if len(parts) > (3 if command == "/model" else 2):
                raise CoordinationError("Use /model <model-id> [effort] or /effort <level>.")
            values = {"model" if command == "/model" else "effort": parts[1]}
            if command == "/model" and len(parts) == 3:
                values["effort"] = parts[2]
            record = self._change_settings(thread_id, values, reconciled_session=reconciled_session,
                                           validate_only=validate_only)
            reply = f"Next message: {record['model']} · {record['effort'] or 'Model default'} reasoning."
        return {"command": {"name": command, "message": reply}, "session": self._record(thread_id)}

    def _creation_settings(self, body: dict) -> tuple[dict, dict]:
        if "quiet" in body and not isinstance(body["quiet"], bool):
            raise CoordinationError("Quiet must be true or false.")
        associations = {key: body[key] for key in ("repository_id", "project_id") if key in body}
        self.store.threads.organization.validate_assignments(**associations)
        workspace_project = self.store.threads.workspace_projects.get(body["workspace_project_id"]) if "workspace_project_id" in body else None
        cwd = body.get("cwd") or (workspace_project or {}).get("default_cwd") or self.cwd or os.getcwd()
        if not isinstance(cwd, str):
            raise CoordinationError("Choose a workspace directory.")
        repository = str(Path(cwd).expanduser().resolve())
        if not Path(repository).is_dir() or not self.allows_workspace(repository):
            raise CoordinationError("Choose an existing directory within this UI's workspace.")
        name = body.get("name") or "New session"
        self._text(name, "Session name", 160)
        client = body.get("client", "codex")
        self._provider(client)
        mode = requested_mode(client, body)
        if "permission_mode" in body:
            validate_mode(mode, self.permission_modes(client, repository))
        yolo = is_legacy_yolo(client, mode)
        record = {"client": client, "cwd": repository, "name": name, "model": body.get("model") or None, "effort": body.get("effort") or None, "yolo": yolo, "permission_mode": mode}
        if record["model"] is None and record["effort"]:
            # The picker can show an inherited model alongside an explicitly
            # saved effort. Resolve the same workspace/provider default before
            # validating that pair, then pin it for this creation.
            effective = session_defaults(self, {"cwd": repository, "client": client})["model"]
            models = self.models(client)
            selected = next((item for item in models if item["model"] == effective), None)
            if selected is None and effective:
                selected = next((item for item in models if item.get("resolvedModel") == effective), None)
            record["model"] = selected["model"] if selected else effective
        record["service_tier"] = body.get("service_tier")
        self._validate_service_tier(record["service_tier"], client, record["model"])
        if record["model"] or record["effort"]:
            self._validate_settings(record["model"], record["effort"], client)
        if workspace_project is not None:
            associations["workspace_project_id"] = workspace_project["id"]
        self._creation_binding(body, record)
        return record, associations

    def instruction_roles(self, client: str = "codex", cwd: str | None = None) -> dict:
        """Provider capability, primary agents and folder rules for a new thread."""
        self._provider(client)
        directory = str(Path(cwd or self.cwd or os.getcwd()).expanduser().resolve())
        if not Path(directory).is_dir() or not self.allows_workspace(directory):
            raise CoordinationError("Choose an existing directory within this UI's workspace.")
        return instruction_bindings.roles(client, directory, self.store)

    def _creation_binding(self, body: dict, record: dict):
        """Validate optional thread instructions before any provider starts."""
        if body.get("system_instructions") is None and body.get("primary_agent") is None:
            return None
        return instruction_bindings.prepare(record["client"], record["cwd"],
                                            system_instructions=body.get("system_instructions"),
                                            primary_agent=body.get("primary_agent"), store=self.store)

    def create(self, body: dict, *, on_created=None, on_validated=None, prepared_binding=None) -> dict:
        record, associations = self._creation_settings(body)
        binding = prepared_binding if prepared_binding is not None else self._creation_binding(body, record)
        if on_validated is not None:
            on_validated(record)
        repository, name, client, yolo = (record[key] for key in ("cwd", "name", "client", "yolo"))
        provider = self._provider(client)
        result = provider.request("thread/start", self._options(record, binding=binding))
        thread_id = result["thread"]["id"]
        if on_created is not None:
            on_created(thread_id)
        now = time.time()
        with self.store._connection() as connection:
            connection.execute("INSERT INTO browser_sessions (thread_id, cwd, name, model, effort, yolo, created_at, updated_at, client, service_tier, permission_mode) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                               (thread_id, repository, name, record["model"], record["effort"], int(yolo), now, now, client, record["service_tier"], record["permission_mode"]))
            instruction_bindings.insert(connection, self.store, thread_id, binding, now)
        try:
            self._capture_settings(thread_id, result)
            self.store.register(session_id=thread_id, client=client, cwd=repository, name=name,
                                creation_title=name if body.get("name") else None)
            self.execution.capture(thread_id)
        except Exception:
            # Do not leave a conversation that has no registered session.
            try:
                with self.store._connection() as connection:
                    connection.execute("DELETE FROM browser_sessions WHERE thread_id = ?", (thread_id,))
                    connection.execute("DELETE FROM thread_instruction_bindings WHERE thread_id = ?", (thread_id,))
                instruction_bindings.forget(self.store)
            except sqlite3.Error:
                logging.getLogger(__name__).warning("Could not remove incomplete browser session %s", thread_id)
            raise
        self.store.threads.update(
            thread_id,
            **associations,
            **({"quiet": True, "reason": "created_quiet"} if body.get("quiet") is True else {}),
        )
        self._remember_thread(result["thread"])
        with self.lock:
            self.loaded.add(thread_id)
            self.loaded_clients[thread_id] = client
            self.last_used[thread_id] = time.monotonic()
        self._publish("browser/changed", {"threadId": thread_id})
        return {"session": self._record(thread_id), "thread": result["thread"]}

    @staticmethod
    def _text(value, label: str, limit: int) -> str:
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise CoordinationError(f"{label} must contain 1–{limit} characters.")
        return value.strip()

    def _await_persistence(self, thread_id: str, *, before_input=False) -> None:
        if self.persistence.flush(key=thread_id, before_input=before_input):
            return
        if self.persistence.failure(thread_id):
            raise BrowserBusyError("Conversation state could not be saved. Review the runtime diagnostic before continuing.")
        raise BrowserBusyError("Conversation state is still being saved. Try again shortly.")

    def _resume_thread(self, thread_id: str, record: dict) -> None:
        """Restore provider context and settings without changing UI placement."""
        if thread_id not in self.loaded:
            self._await_persistence(thread_id)
        if record["archived"]:
            self._rpc(thread_id).request("thread/unarchive", {"threadId": thread_id})
            with self.store._connection() as db:
                db.execute("UPDATE browser_sessions SET archived = 0 WHERE thread_id = ?", (thread_id,))
        if thread_id not in self.loaded:
            # Overlap the saved transcript read with Codex reopening its
            # rollout. The persistence barrier above must precede both reads.
            loading = None
            if record["client"] == "codex" and thread_id not in self.histories:
                loading = self.external_history_reader.submit(self._load_history_unlocked, thread_id, for_update=True)
            try:
                result = self._resume_provider_thread(self._rpc(thread_id), thread_id, record)
            finally:
                if loading is not None and not loading.cancel():
                    loading.result()
            if record["client"] == "codex":
                self._restore_subagents(thread_id)
            self._capture_settings(thread_id, result)
            self.store.register(session_id=thread_id, client=record["client"], cwd=record["cwd"], name=record["name"])
            with self.lock:
                self.loaded.add(thread_id)
                self.loaded_clients[thread_id] = record["client"]
            if not callable(getattr(self._rpc(thread_id), "reconcile_history", None)):
                self._remember_thread(result["thread"], copy_result=False)

    def read(
        self,
        thread_id: str,
        *,
        recent: bool = False,
        snapshot: bool = False,
        before_seq: int | None = None,
        limit: int = RECENT_TURNS,
    ) -> dict:
        """Read a conversation; ``recent`` / ``before_seq`` returns a bounded window."""
        self._refresh_provider_outputs(thread_id)
        is_browser = self.store.threads.is_browser_session(thread_id)
        windowed = recent or before_seq is not None
        if not is_browser or windowed or snapshot:
            if is_browser:
                detail = self._read_snapshot(thread_id, recent=windowed, before_seq=before_seq, limit=limit)
            else:
                detail = self._read_external_snapshot(
                    self.work_thread(thread_id), recent=windowed, before_seq=before_seq, limit=limit,
                )
            if windowed:
                detail["thread"] = annotate_turn_origins(
                    db_reader=self.store, thread_id=thread_id, thread=detail["thread"],
                )
            return detail
        with self._thread_lock(thread_id):
            with self.lock:
                revision = self.turn_revisions.get(thread_id, 0)
                self.last_used[thread_id] = time.monotonic()
            record = self._record(thread_id)
            if record["archived"] or self.store.threads.is_archived(thread_id):
                thread = self._read_thread(thread_id)
            elif thread_id not in self.loaded:
                self._resume_thread(thread_id, record)
                record = self._record(thread_id)
                thread = self._read_thread(thread_id)
            else:
                thread = self._read_thread(thread_id)
            self._reconcile_turn(thread_id, thread, revision)
            with self.lock:
                active_turn = self.active.get(thread_id)
                running = thread_id in self.active
            thread = self.reviews.public_history(thread_id, thread)
            return {"session": record, "thread": thread, "work_thread": self.work_thread(thread_id), "requests": self.pending_requests(thread_id),
                    "acceptedMessages": self.submissions.accepted(thread_id, thread, active_turn=active_turn),
                    "activeTurn": active_turn, "running": running,
                    "coordinationMessages": self._message_timeline(thread_id, record["cwd"]),
                    "dispatchRequests": self.dispatch.receipts(thread_id),
                    "dispatchSettings": self.dispatch.settings(thread_id),
                    "reviews": self.reviews.list(thread_id),
                    "queuedMessages": self.queue.list(thread_id)}

    def _output_record(self, thread_id: str, turn_id: str, item_id: str) -> dict | None:
        """The retention record that decides whether an item's stored output may be served.

        A resident item decides: its own published record, or the saved record of a
        recovered file whose SHA-256 is the digest the resident item names. The
        saved turn alone decides only for items that are not resident.
        """
        resident = None
        with self.lock:
            item = self._history_item(self.histories.get(thread_id), turn_id, item_id)
            if isinstance(item, dict):
                record = item.get(RETENTION_FIELD)
                streaming = (turn_id, item_id) in (self.output_accumulators.get(thread_id) or {})
                turn = next((entry for entry in reversed((self.histories.get(thread_id) or {}).get("turns") or [])
                             if str(entry.get("id") or "") == turn_id), {})
                if streaming or (item.get("status") == "inProgress" and turn.get("status") == "inProgress"):
                    return None  # A running output has no complete file yet.
                # The resident item decides; its record names the file only once it is published,
                # or names the digest a recovered file must have.
                if isinstance(record, dict) and isinstance(record.get("storedSha256"), str):
                    return dict(record)
                resident = _recovery_terms(record) if isinstance(record, dict) else None
                if resident is None:
                    return None
        transcripts = self.store.transcripts
        if resident is None and hasattr(transcripts, "read_turn_current"):
            # Not resident: the live journal of an earlier process may hold a later revision
            # than the saved row, which then never decides.
            try:
                saved = transcripts.read_turn_current(thread_id, turn_id) or {}
            except (JournalBusy, OSError):
                return None  # Unavailable for now: the request fails cleanly and may be repeated.
        else:
            saved = transcripts.read_turn_full(thread_id, turn_id) or {}
        item = next((entry for entry in reversed(saved.get("items") or [])
                     if isinstance(entry, dict) and str(entry.get("id")) == item_id), None)
        if resident is None and isinstance(item, dict) and item.get("status") == "inProgress" \
                and saved.get("status") == "inProgress":
            return None  # A running output has no complete file yet.
        record = item.get(RETENTION_FIELD) if isinstance(item, dict) else None
        if isinstance(record, dict) and isinstance(record.get("storedSha256"), str) and (
                resident is None or record["storedSha256"] == resident[1] or (
                    resident[1] is None and (record.get("characters"), record.get(REVISION_FIELD))
                    == (resident[0], resident[2]))):
            return record
        # An output no save published (its file write failed, or reading a kept journal failed
        # when its turn ended) is published from the kept journals: once its SHA-256 matches,
        # or, without one, once one stream of the revision its record names is whole.
        terms = resident or (_recovery_terms(record) if isinstance(record, dict) else None)
        if terms is None:
            return None
        characters, expected, revision = terms
        if expected is not None:
            recover = getattr(transcripts, "recover_output", None)
            size = recover(thread_id, turn_id, item_id, characters, expected) if recover is not None else None
            return None if size is None else {"storedBytes": size, "storedSha256": expected}
        recover = getattr(transcripts, "recover_revision_output", None)
        published = recover(thread_id, turn_id, item_id, characters, revision) if recover is not None else None
        return None if published is None else {"storedBytes": published[0], "storedSha256": published[1]}

    def open_output(self, thread_id: str, turn_id: str, item_id: str):
        """Open the stored complete output of one item for reading, or return None.

        The open file must have exactly the size and SHA-256 its record names; the
        check applies to the descriptor the caller reads, so a replacement after
        the check cannot be served.
        """
        self.work_thread(thread_id, history=False)
        record = self._output_record(thread_id, turn_id, item_id)
        size, expected = (record or {}).get("storedBytes"), (record or {}).get("storedSha256")
        if not isinstance(size, int) or not isinstance(expected, str):
            return None
        try:
            handle = open(self.store.transcripts.stored_output_path(thread_id, turn_id, item_id, expected), "rb")
        except OSError:
            return None
        try:
            stat = os.fstat(handle.fileno())
            if stat.st_size != size:
                handle.close()
                return None
            key = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            with self.output_io_lock:
                verified = self.verified_outputs.get(key)
            if verified is None:
                verified = handle_digest(handle)
                with self.output_io_lock:
                    if len(self.verified_outputs) >= 64:
                        self.verified_outputs.clear()
                    self.verified_outputs[key] = verified
            if verified != expected:
                handle.close()
                return None
            return handle
        except OSError:
            handle.close()
            return None

    def output_file(self, thread_id: str, turn_id: str, item_id: str) -> Path | None:
        """The path of an item's verified stored output, or None (see ``open_output``)."""
        handle = self.open_output(thread_id, turn_id, item_id)
        if handle is None:
            return None
        handle.close()
        return Path(handle.name)

    def read_turn_full(self, thread_id: str, turn_id: str) -> dict | None:
        """Read one complete turn (full tool outputs) from resident state or turns.full.jsonl."""
        self._refresh_provider_outputs(thread_id)
        self.work_thread(thread_id, history=False)
        with self.lock:
            resident = self.histories.get(thread_id)
            if resident is not None:
                self._render_outputs_locked(thread_id)
                found = next((t for t in reversed(resident.get("turns") or []) if t.get("id") == turn_id), None)
                if found is not None:
                    return copy.deepcopy(found)
        full_turn = self.store.transcripts.read_turn_full(thread_id, turn_id)
        if full_turn is not None:
            return full_turn
        if not self.store.transcripts.has_thread(thread_id):
            fallback = read_history(self.store, thread_id)
            if isinstance(fallback, dict):
                found = next((t for t in reversed(fallback.get("turns") or []) if t.get("id") == turn_id), None)
                if found is not None:
                    return found
        return None

    def _read_external_snapshot(
        self,
        work_thread: dict,
        *,
        recent: bool,
        before_seq: int | None = None,
        limit: int = RECENT_TURNS,
    ) -> dict:
        """Read native history without acquiring execution or changing metadata."""
        thread_id = work_thread["thread_id"]
        thread = {"id": thread_id, "turns": [], "historyUnavailable": True}
        native_subagent = bool(work_thread.get("native_subagent"))
        if native_subagent:
            # The provider's own transcript, wherever the provider now keeps it.
            try:
                with self.lock:
                    if self.closed:
                        raise CoordinationError("Browser sessions are closed.")
                    pending = self.external_history_reader.submit(self.native_subagents.read_history, thread_id)
                thread = pending.result()
                thread["historyUnavailable"] = False
                thread["turns"] = [retain_turn(turn) for turn in thread.get("turns") or []]
            except CoordinationError as exc:
                thread["historyError"] = str(exc)
            except (OSError, ValueError):
                thread["historyError"] = "This subagent transcript cannot be read."
        if work_thread["client"] == "kimi" and work_thread.get("native_id"):
            try:
                thread = read_kimi_external(work_thread)
                thread["turns"] = [retain_turn(turn) for turn in thread["turns"]]
            except (OSError, ValueError, CoordinationError):
                thread["historyError"] = "The native Kimi journal is unavailable or has an unsupported format."
        if work_thread["client"] == "codex" and not native_subagent:
            try:
                with self.lock:
                    if self.closed:
                        raise CoordinationError("Browser sessions are closed.")
                    pending = self.external_history_reader.submit(self._stored_thread, thread_id)
                thread = pending.result()
                thread["historyUnavailable"] = False
                # Native history of an unowned conversation is shortened, not stored.
                if isinstance(thread.get("turns"), list):
                    thread["turns"] = [retain_turn(turn) for turn in thread["turns"]]
            except (CoordinationError, OSError) as exc:
                thread["historyError"] = "Saved conversation history could not be read: " + str(exc)
        if recent or before_seq is not None:
            thread = recent_view(thread, before_seq=before_seq, limit=limit)
        return {"session": {"thread_id": thread_id, "cwd": work_thread["cwd"], "client": work_thread["client"]},
                "thread": thread, "work_thread": work_thread, "requests": [], "running": False, "activeTurn": None,
                "coordinationMessages": [] if work_thread.get("native_id") else self._message_timeline(thread_id, work_thread["cwd"]),
                "dispatchRequests": [], "reviews": [], "queuedMessages": []}

    def _read_snapshot(
        self,
        thread_id: str,
        *,
        recent: bool = True,
        before_seq: int | None = None,
        limit: int = RECENT_TURNS,
        synchronized: bool = False,
        include_messages: bool = True,
        checkpoint_history: bool | None = None,
        family=None,
    ) -> dict:
        """Open from saved history and received events, without provider admission."""
        record = self._record(thread_id)
        projection = getattr(self, "projection", None)
        observation = None if synchronized else getattr(projection, "unloaded_observation", None)
        if observation is not None and getattr(projection.in_event, "active", False):
            observation = None
        unloaded = observation is not None and thread_id not in observation["excluded"]
        omitted_turns = 0
        resident = None
        if unloaded:
            runtime_state = ({}, False, False, None)
            thread, active_turn = None, None
            revision = observation["revisions"].get(thread_id, 0)
        else:
            with self.lock:
                self.last_used[thread_id] = time.monotonic()
                resident = self.histories.get(thread_id)
                active_turn = self.active.get(thread_id)
                runtime_state = self._thread_runtime_state(thread_id)
                revision = self.turn_revisions.get(thread_id, 0)
                if resident is not None:
                    self._render_outputs_locked(thread_id)
                    turns = resident.get("turns") or []
                    if recent or before_seq is not None:
                        end = len(turns) if before_seq is None else max(0, min(len(turns), before_seq))
                        start = max(0, end - limit)
                        omitted_turns = start
                        meta = {k: copy.deepcopy(v) for k, v in resident.items() if k != "turns"}
                        # Only a live turn mutates under provider streaming; finalized turns
                        # are abridged into fresh structures after releasing self.lock.
                        meta["turns"] = [
                            copy.deepcopy(turn)
                            if turn.get("status") == "inProgress" or turn.get("id") == active_turn
                            else {**turn, "items": list(turn.get("items") or ())}
                            for turn in turns[start:end]
                        ]
                        thread = meta
                    else:
                        snap, _ = self._snapshot_for_save_locked(thread_id)
                        thread = snap
                else:
                    thread = None
            if thread is not None and not (recent or before_seq is not None):
                thread = copy.deepcopy(thread)
        waiting, running, _, _ = runtime_state
        work_thread = self.work_thread(
            thread_id, _runtime=runtime_state, checkpoint_history=checkpoint_history,
            _creators=family.creators if family is not None else None,
            _relations=family.relations if family is not None else None)
        if not running and work_thread["status"] == "running":
            active_turn, running = work_thread["turn_id"], True
        needs_outcome = (
            before_seq is None
            and work_thread["turn_id"]
            and (work_thread["turn_active"] or not work_thread["turn_completion"])
        )
        saved_window = thread is None and (recent or before_seq is not None)
        if thread is None:
            thread = read_history(
                self.store,
                thread_id,
                windows=self.saved_history_windows if saved_window else None,
                live_turn=active_turn,
                before_seq=before_seq,
                limit=limit,
            )
            if thread is None:
                saved_window = False
                thread = {"id": thread_id, "turns": [], "historyUnavailable": True}
            elif self._recovered_from_stale_journal(thread_id, thread):
                self._commit_stale_journal(thread_id)
        if unloaded and projection.unloaded_observation is not observation:
            return self._read_snapshot(
                thread_id,
                recent=recent,
                before_seq=before_seq,
                limit=limit,
                synchronized=True,
                include_messages=include_messages,
                checkpoint_history=checkpoint_history,
                family=family,
            )
        if saved_window and needs_outcome:
            if any(turn.get("id") == work_thread["turn_id"] for turn in thread.get("turns", [])):
                self._schedule_saved_completion(thread_id, thread, work_thread, revision)
            else:
                single = self.store.transcripts.read_turn_full(thread_id, work_thread["turn_id"])
                if single is not None:
                    self._schedule_saved_completion(thread_id, {"turns": [single]}, work_thread, revision)
                elif not self.store.transcripts.has_thread(thread_id):
                    full_fallback = read_history(self.store, thread_id)
                    if isinstance(full_fallback, dict):
                        self._schedule_saved_completion(thread_id, full_fallback, work_thread, revision)
        elif not saved_window:
            if before_seq is None:
                if omitted_turns and needs_outcome and not any(
                    turn.get("id") == work_thread["turn_id"] for turn in thread["turns"]
                ):
                    with self.lock:
                        if (
                            self.histories.get(thread_id) is resident
                            and self.turn_revisions.get(thread_id, 0) == revision
                        ):
                            self._schedule_saved_completion(thread_id, resident, work_thread, revision)
                else:
                    self._schedule_saved_completion(thread_id, thread, work_thread, revision)
            if recent or before_seq is not None:
                thread = recent_view(thread, live_turn=active_turn, limit=limit)
                thread["earlierTurns"] += omitted_turns
                if thread["earlierTurns"] > 0:
                    thread["beforeSeq"] = thread["earlierTurns"]
        thread = self.reviews.public_history(thread_id, thread)
        return {"session": record, "thread": thread,
                "acceptedMessages": self.submissions.accepted(thread_id, thread, active_turn=active_turn),
                "work_thread": work_thread, "requests": self._public_requests(waiting.values()),
                "activeTurn": active_turn, "running": running,
                "coordinationMessages": self._message_timeline(thread_id, record["cwd"]) if include_messages else [],
                "dispatchRequests": self.dispatch.receipts(thread_id),
                "dispatchSettings": self.dispatch.settings(thread_id),
                "reviews": self.reviews.list(thread_id), "queuedMessages": self.queue.list(thread_id)}

    def _read_sidecars_snapshot(self, db, thread_id: str, *, is_browser_session: bool) -> dict:
        """Project sidecar watches and pending requests inside a query-only scope without DB mutation."""
        if not is_browser_session:
            return {"watches": [], "requests": []}
        watches = []
        if has_table(db, "sidecar_watches"):
            rows = db.execute(
                "SELECT * FROM sidecar_watches WHERE target_id = ? OR sidecar_id = ? ORDER BY created_at DESC",
                (thread_id, thread_id),
            ).fetchall()
            watches = self.sidecars.watches.describe_many(db, rows)
        requests = []
        if has_table(db, "app_control_requests"):
            from .app_control import LEASE_SECONDS
            cutoff = self.store.clock() - LEASE_SECONDS
            has_runtimes = has_table(db, "app_control_runtimes")
            has_index = bool(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name='app_control_sidecar_requests'"
                ).fetchone()
            )
            indexed = " INDEXED BY app_control_sidecar_requests" if has_index else ""
            req_rows = db.execute(
                f"""SELECT * FROM app_control_requests{indexed}
                    WHERE operation = 'sidecar' AND status NOT IN ('completed', 'cancelled')
                      AND json_extract(payload_json, '$.target_id') = ?""",
                (thread_id,),
            ).fetchall()
            for row in req_rows:
                status = row["status"]
                error = row["error"]
                if status == "running" and row["updated_at"] < cutoff:
                    alive = (
                        db.execute(
                            "SELECT 1 FROM app_control_runtimes WHERE id = ? AND heartbeat >= ?",
                            (row["owner"], cutoff),
                        ).fetchone()
                        if has_runtimes
                        else None
                    )
                    if not alive:
                        status = "uncertain"
                        error = (
                            "The app runtime stopped before confirming the result. "
                            "Inspect the conversation before retrying."
                        )
                elif status == "queued_sidecar":
                    status = "queued"
                item = {
                    "request_id": row["request_id"],
                    "operation": row["operation"],
                    "status": status,
                    "thread_id": row["thread_id"],
                    "error": error,
                    "result": json.loads(row["result_json"]) if row["result_json"] else None,
                }
                if status == "queued":
                    item["message"] = (
                        "Queued for Ribbon Field. The app must be running in this workspace; "
                        "settings and project moves wait for idle."
                    )
                requests.append(item)
        return {"watches": watches, "requests": requests}

    @staticmethod
    def _visible_turn_message_anchors(turns: list[dict]) -> tuple[list[str], set[int], float | None]:
        turn_ids: list[str] = []
        referenced_ids: set[int] = set()
        earliest_at: float | None = None
        delivery_prefix = "[Automatic Agent Coord message delivery — not a human message]"
        for turn in turns:
            if not isinstance(turn, dict):
                continue
            tid = turn.get("id")
            if isinstance(tid, str) and tid:
                turn_ids.append(tid)
            turn_ts = seconds(turn.get("startedAt") or turn.get("started_at"))
            if turn_ts is not None and (earliest_at is None or turn_ts < earliest_at):
                earliest_at = turn_ts
            for item in turn.get("items") or ():
                if not isinstance(item, dict):
                    continue
                item_ts = seconds(item.get("timelineAt"))
                if item_ts is not None and (earliest_at is None or item_ts < earliest_at):
                    earliest_at = item_ts
                if item.get("type") == "userMessage":
                    text = "\n".join(
                        part.get("text", "")
                        for part in (item.get("content") or ())
                        if isinstance(part, dict) and isinstance(part.get("text"), str)
                    )
                    if text.startswith(delivery_prefix):
                        for line in text.splitlines()[2:]:
                            stripped = line.strip()
                            if not stripped or not stripped.startswith("{"):
                                continue
                            try:
                                parsed = json.loads(stripped)
                            except ValueError:
                                continue
                            if isinstance(parsed, dict) and type(parsed.get("id")) is int:
                                referenced_ids.add(parsed["id"])
        return turn_ids, referenced_ids, earliest_at

    def open_conversation(
        self,
        thread_id: str,
        *,
        recent: bool = True,
        before_seq: int | None = None,
        limit: int = RECENT_TURNS,
        schedules_revision: str | None = None,
    ) -> dict:
        """Composite read-only conversation open payload without provider process resumes or DB writes."""
        from .agent_tree import agent_tree
        from .thread_control import ThreadControl

        self._refresh_provider_outputs(thread_id)
        recent_open = bool(recent and before_seq is None)
        if recent_open:
            # Opening a conversation records the provider subagents of its
            # family, off this read; the change it publishes repaints the tree.
            self.synchronize_native_subagents(thread_id)
        with self.store.reading():
            # One stamp-validated family snapshot serves the thread record, the
            # family tree and every creator lookup of this open.
            family = self.family_snapshot()
            # A recent open carries the latest checkpoint and the count of the
            # history, which transfers when the user opens its disclosure.
            checkpoint_history = not recent_open
            is_browser = self.store.threads.is_browser_session(thread_id)
            if is_browser:
                detail = self._read_snapshot(
                    thread_id,
                    recent=recent or before_seq is not None,
                    before_seq=before_seq,
                    limit=limit,
                    include_messages=False,
                    checkpoint_history=checkpoint_history,
                    family=family,
                )
            elif (work := self.work_thread(thread_id, checkpoint_history=checkpoint_history,
                                           _creators=family.creators,
                                           _relations=family.relations)).get("native_subagent"):
                # A provider's own subagent: its transcript is the provider's file.
                detail = self._read_external_snapshot(work, recent=recent or before_seq is not None,
                                                      before_seq=before_seq, limit=limit)
                detail["coordinationMessages"] = []
            else:
                windowed = recent or before_seq is not None
                saved = read_history(
                    self.store,
                    thread_id,
                    windows=self.saved_history_windows if windowed else None,
                    before_seq=before_seq,
                    limit=limit,
                )
                if saved is None:
                    # This open shows only the transcript the app saved. A session the
                    # app does not run (a terminal agent, a registered command-line
                    # process) has none unless one was saved; nothing failed to load.
                    thread_payload = {"id": thread_id, "turns": [], "historyUnavailable": False}
                    if windowed:
                        thread_payload = recent_view(thread_payload, before_seq=before_seq, limit=limit)
                else:
                    thread_payload = saved
                detail = {
                    "session": {"thread_id": thread_id, "cwd": work["cwd"], "client": work["client"]},
                    "thread": thread_payload,
                    "work_thread": work,
                    "requests": [],
                    "running": False,
                    "activeTurn": None,
                    "coordinationMessages": [],
                    "dispatchRequests": [],
                    "reviews": [],
                    "queuedMessages": [],
                }
            work = detail["work_thread"]
            thread_cwd = detail["session"].get("cwd") or work["cwd"]
            if recent_open:
                visible_turn_ids, referenced_message_ids, earliest_turn_at = self._visible_turn_message_anchors(
                    detail["thread"].get("turns") or []
                )
                messages, omitted_messages, messages_windowed = message_timeline_window(
                    self.store,
                    thread_id,
                    self.cwd if matches_workspace(thread_cwd, self.cwd) else None,
                    visible_turn_ids=visible_turn_ids,
                    referenced_message_ids=referenced_message_ids,
                    earliest_turn_at=earliest_turn_at,
                    include_dispatcher_handoffs=bool(work.get("dispatcher")),
                )
                detail["coordinationMessages"] = messages
                if messages_windowed:
                    detail["coordinationMessagesWindowed"] = True
                    detail["earlierCoordinationMessages"] = omitted_messages
                if is_browser or self.store.transcripts.has_thread(thread_id):
                    detail["thread"] = defer_completed_turn_work(
                        detail["thread"],
                        live_turn=detail.get("activeTurn"),
                    )
            else:
                detail["coordinationMessages"] = self._message_timeline(thread_id, thread_cwd)
            with self.store._connection() as db:
                close_status = ThreadControl(self.store).status(work["thread_id"], db=db)
                sidecars = self._read_sidecars_snapshot(db, thread_id, is_browser_session=is_browser)
            work["close_when_done"] = close_status
            detail["close_when_done"] = close_status
            # The conversation's own open asks; the workspace list and its count come from GET /api/asks.
            detail["asks"] = self.store.asks.overview(status="open", session_id=thread_id)
            detail["thread"] = annotate_turn_origins(db_reader=self.store, thread_id=thread_id, thread=detail["thread"])
            detail["agent_tree"] = agent_tree(
                self,
                thread_id,
                include_closed=not recent_open,
                creators=family.creators,
                parents=family.parents,
                relations=family.relations,
                selected=work,
            )
            detail["sidecars"] = sidecars
            effective_schedules_revision = schedules_revision if recent_open else None
            sched_rev, sched_list, thread_scheds = self.schedules.for_conversation_open(
                thread_id,
                client_revision=effective_schedules_revision,
            )
            detail["schedules"] = sched_list
            detail["schedulesRevision"] = sched_rev
            if sched_list is None:
                detail["threadSchedules"] = thread_scheds
            client = detail["session"].get("client") or work.get("client") or "codex"
            detail["models"] = self.cached_models(client) if is_browser else None
            return detail

    def _schedule_saved_completion(self, thread_id, history, work_thread, revision):
        """Recover a proven terminal outcome after a crash, outside the read."""
        if work_thread["turn_completion"] and not work_thread["turn_active"]:
            return
        turn = next((turn for turn in reversed(history.get("turns", []))
                     if turn.get("id") == work_thread["turn_id"]), None)
        if not turn or turn.get("status") not in {"completed", "failed", "interrupted"}:
            return  # A missing or in-progress mirror cannot establish an outcome.
        terminal = {key: copy.deepcopy(turn[key]) for key in ("id", "status", "error", "termination") if key in turn}
        if terminal["status"] == "completed" and (notice := turn_notice(turn.get("items", []))):
            terminal.update(status="failed", error={"message": notice}, termination=dict(NOTICE_TERMINATION))
        observed = seconds(turn.get("completedAt"))
        params = {"threadId": thread_id, "turn": terminal,
                  "turn_observed_at": observed if observed is not None else self.store.clock()}
        self.persistence.submit(lambda: self._recover_saved_completion(thread_id, params, revision),
                                key=thread_id, coalesce=("saved-completion", terminal["id"], revision))

    def _recover_saved_completion(self, thread_id, params, revision):
        turn_id = params["turn"]["id"]
        with self.lock:
            if (self.turn_revisions.get(thread_id, 0) != revision
                    or thread_id in self.active and self.active[thread_id] != turn_id):
                return
        # _persist_event checks the durable identity before reconciliation, and
        # the session-flag update checks it atomically again. No provider call
        # or prompt is needed to restore this exact saved terminal outcome.
        self._persist_event("turn/completed", params, set())
        with self.store.reading(), self.store._connection() as db:
            confirmed = db.execute("""SELECT 1 FROM work_threads t JOIN turn_completions c
                ON c.thread_id = t.thread_id AND c.turn_key = t.turn_key
                WHERE t.thread_id = ? AND t.turn_id = ?""", (thread_id, turn_id)).fetchone()
        if not confirmed:
            return
        with self.lock:
            if (self.turn_revisions.get(thread_id, 0) != revision
                    or thread_id in self.active and self.active[thread_id] != turn_id):
                return
            self.active.pop(thread_id, None)
            status = params["turn"]["status"]
            self.execution.capture(thread_id, state="idle" if status == "completed" else status,
                                   source="saved_history", turn_id=turn_id)
        self._publish("browser/changed", {"threadId": thread_id})

    def _reconcile_turn(self, thread_id, thread, revision):
        """Repair a missed completion in both live and durable state."""
        with self.store.reading():
            current = self.store.threads.get(thread_id, history=False)
            session = self.store.get_session(thread_id)
        emit_completion = None
        with self.lock:
            if revision != self.turn_revisions.get(thread_id, 0):
                return
            turns = thread.get("turns", [])
            latest = turns[-1] if turns else {}
            known = self.active.get(thread_id)
            expected = known or current["turn_id"]
            if latest.get("id") == expected and latest.get("status") in {"completed", "failed", "interrupted"}:
                if known or session["turn_active"] or not current["turn_completion"]:
                    emit_completion = copy.deepcopy(latest)
            else:
                status = thread.get("status", {}).get("type")
                missing_live_turn = known and not any(t["id"] == known for t in turns)
                if status in {"idle", "notLoaded"}:
                    self.active.pop(thread_id, None)
                elif not missing_live_turn:
                    if latest.get("status") == "inProgress":
                        self.active[thread_id] = latest["id"]
                    elif status != "active":
                        self.active.pop(thread_id, None)
                if self.active.get(thread_id) != known:
                    self.execution.capture(thread_id, state="unknown", source="provider_read",
                                           turn_id=self.active.get(thread_id) or expected)
                return
        if emit_completion is not None:
            self._event({"method": "turn/completed", "params": {
                "threadId": thread_id, "turn": emit_completion}})

    def review_failed_turn(self, thread_id: str, turn_id: str) -> dict:
        """Read native execution before preparing a deliberate continuation."""
        with self._thread_lock(thread_id):
            self._await_persistence(thread_id)
            detail = self.read(thread_id)
            self._check_failed_turn(thread_id, turn_id, detail["thread"])
            return detail

    def _check_failed_turn(self, thread_id, turn_id, thread):
        with self.lock:
            turns = thread.get("turns") or []
            if (not isinstance(turn_id, str) or not turn_id or thread.get("historyUnavailable")
                    or thread_id in self.active or self.pending_requests(thread_id)
                    or not turns or turns[-1].get("id") != turn_id or turns[-1].get("status") != "failed"):
                raise BrowserBusyError("The failed turn is no longer current or native execution is unconfirmed. Review the conversation before continuing.")

    def submit(self, thread_id: str, body: dict, *, queued=False, transfer=False, guard=None) -> dict:
        """User composer entry point. Internal deliveries bypass routing.

        guard(db), when given, runs in the transaction that accepts a new submission.
        """
        if guard is not None and (transfer or queued or body.get("review") is not None):
            raise CoordinationError("A guarded submission is a direct message.")
        if "quiet" in body and not isinstance(body["quiet"], bool):
            raise CoordinationError("Quiet must be true or false.")
        mark_quiet = body.get("quiet") is True
        # The acknowledgement may commit on a provider thread; keep the requester.
        origin = CHANGE_ORIGIN.get()
        context = activity_context(body)
        request_id = body.get("requestId")
        event_id = ("request:" + str(uuid.uuid5(uuid.NAMESPACE_URL, thread_id + ":" + request_id))
                    if request_id else None)
        activity_recorded = False
        quiet_recorded = False

        def record_inline_activity(db, res):
            nonlocal activity_recorded, quiet_recorded
            cmd = res.get("command")
            if mark_quiet and not cmd:
                before = self.store.threads.audited_state(db, thread_id)
                db.execute("UPDATE work_threads SET quiet = 1 WHERE thread_id = ? AND quiet = 0", (thread_id,))
                self.store.threads.record_state_change(db, thread_id, before, origin=origin, reason="quiet_message")
                quiet_recorded = True
            t_id = res.get("turnId") or (res.get("turn") or {}).get("id")
            record_accepted(
                self.store,
                "decision_submitted" if cmd else "message_submitted",
                thread_id,
                context=context,
                turn_id=t_id,
                event_id=event_id,
                details={
                    "action": cmd.get("name") if isinstance(cmd, dict) else "message",
                    "queued": bool(res.get("queued")),
                    "request_id": res.get("id"),
                },
                connection=db,
            )
            activity_recorded = True

        with self.store._writer.measure_request("send.execution"):
            if transfer:
                # This intent was accepted as an ordinary message. Its first
                # canonical effect is the immutable receipt reservation, even
                # if dispatcher settings changed during the coordinator switch.
                result = self.submissions.run(
                    thread_id,
                    body,
                    lambda: self._send_composer(thread_id, body),
                    on_complete_db=record_inline_activity,
                )
            else:
                result = self._submit(thread_id, body, queued=queued, on_complete_db=record_inline_activity, guard=guard)
        send_stage("publish")
        if mark_quiet and not quiet_recorded and not result.get("command"):
            self.store.threads.update(thread_id, quiet=True, return_thread=False, origin=origin)
            self._publish("browser/changed", {"threadId": thread_id})
        if result.get("acceptedMessage"):
            # Only a committed completed receipt proves provider acceptance.
            # Replayed receipts retain their identity; windows reconcile them once.
            self._publish("browser/messageAccepted", result["acceptedMessage"])
        if not activity_recorded:
            command = result.get("command")
            turn_id = result.get("turnId") or (result.get("turn") or {}).get("id")
            with self.store._writer.measure_request("send.activity"):
                record_accepted(self.store, "decision_submitted" if command else "message_submitted", thread_id,
                    context=context, turn_id=turn_id, event_id=event_id,
                    details={"action": command.get("name") if isinstance(command, dict) else "message",
                             "queued": bool(result.get("queued")), "request_id": result.get("id")})
        return result

    def _submit(self, thread_id: str, body: dict, *, queued=False, on_complete_db=None, guard=None) -> dict:
        message = body.get("message", "")
        if body.get("continueAfterTurnId") is not None and (
                queued or body.get("review") is not None or self.dispatch.settings(thread_id)["enabled"]):
            raise BrowserBusyError("Continue from saved progress with a direct message, without queueing or review routing.")
        if compact_command(message):
            if body.get("images"):
                raise BrowserNotSubmittedError("Remove attached images before using /compact.")
            if body.get("review") is not None:
                raise BrowserNotSubmittedError("Send /compact directly without a review.")
        if body.get("review") is not None:
            if queued:
                raise CoordinationError("Send a reviewed request from an idle conversation; it cannot be queued.")
            return self.reviews.submit(thread_id, body)
        if self.dispatch.settings(thread_id)["enabled"] and not (isinstance(message, str) and message.strip().startswith("/")):
            return self.dispatch.submit(thread_id, body, guard=guard)
        # The receipt identifies the request as the composer sent it. A retry
        # after the turn ends must find the receipt of a deferred command.
        requested_queued = queued
        deferred = turn_bound_command(message) and not body.get("images") and (
            queued or self._turn_in_progress(thread_id))
        if deferred:
            # A runtime command cannot run inside a turn and must never reach
            # the model as steering text. Reject what can never run, then hold
            # the command in the queue until the active turn ends.
            self._admit_deferred_command(thread_id, message)
            body = {key: value for key, value in body.items()
                    if key not in {"expectedTurnId", "continueAfterTurnId"}}
            queued = True
        elif compact_command(message) and body.get("expectedTurnId"):
            # The targeted turn already ended: compact now.
            body = {key: value for key, value in body.items() if key != "expectedTurnId"}
        held = (not queued and not compact_command(message) and not body.get("continueAfterTurnId")
                and self._provider_compacting(thread_id))
        awaiting_decision = (self.loaded_clients.get(thread_id) == "kimi" and not body.get("expectedTurnId")
                             and self.pending_requests(thread_id))
        if held or awaiting_decision:
            # Compaction cannot be steered. Hold the message until it finishes,
            # then run it on the compacted context.
            queued = True
        def deliver():
            if not queued:
                return self._send_composer(thread_id, body)
            entry = self.queue.enqueue(thread_id, body)
            # Saved with the receipt, so a retried request reports it too.
            return {**entry, "queuedReason": "turn"} if deferred else entry

        result = self.submissions.run(thread_id, body, deliver,
            queued=requested_queued if deferred or held or awaiting_decision else queued, on_complete_db=on_complete_db,
            guard=guard)
        return {**result, "queuedReason": "compaction"} if held and isinstance(result, dict) else result

    def _turn_in_progress(self, thread_id):
        """Whether a turn or native compaction is running, so a runtime command must wait."""
        with self.lock:
            if thread_id in self.active:
                return True
        return self._provider_compacting(thread_id)

    def _admit_deferred_command(self, thread_id, message):
        """Reject, before queueing, a runtime command that cannot run when the turn ends."""
        compact = compact_command(message)
        if compact is None:
            # Settings and directory commands validate against the saved
            # session without changing it; the queue applies them later.
            self._command(thread_id, message, validate_only=True)
            return
        record = self._record(thread_id)
        if record["client"] == "codex" and compact != "/compact":
            raise BrowserNotSubmittedError("Codex accepts /compact without instructions.")
        if record.get("supports_compaction") is False:
            raise BrowserNotSubmittedError(f"This {record['client'].capitalize()} runtime does not offer /compact.")

    def _send_composer(self, thread_id: str, body: dict) -> dict:
        # Enter means deliver this user message. The visible turn can finish
        # while reconciliation or native steering is in flight. Only a proven
        # rejection permits one handoff; a lost response must never be replayed.
        send_stage("conversation_lock_wait")
        with self._thread_lock(thread_id):
            send_stage("conversation_locked")
            accepted_input = {}
            try:
                result = self.send(thread_id, body, accepted_input=accepted_input)
            except BrowserTurnChangedError as rejected:
                send_stage("handoff")
                expected_turn = rejected.attempted_turn_id or body.get("expectedTurnId")
                if not expected_turn or (body.get("expectedTurnId") and self._record(thread_id)["client"] == "kimi"):
                    raise
                try:
                    self.read(thread_id)
                    self._await_persistence(thread_id)
                except Exception as error:
                    # The original attempt was rejected, and no retry crossed
                    # the native submission boundary. Retain a retryable receipt.
                    raise BrowserTurnChangedError(str(error)) from error
                result = self.send(thread_id, body, start_only=True, completed_turn_id=expected_turn,
                                   accepted_input=accepted_input)
            return {**result, "acceptedMessage": accepted_input} if accepted_input.get("turnId") else result

    def send(self, thread_id: str, body: dict, *, start_only: bool = False, automatic: bool = False,
             preserve_text: bool = False, literal: bool = False, recovery=None, completed_turn_id: str | None = None,
             coordination_delivery=None, accepted_input=None, provenance_label: str | None = None,
             admission=None, agent_user_prompt=False, input_origin: str | None = None,
             silent_completion: bool = False) -> dict:
        """Send input to a thread.

        ``input_origin`` names the runtime source of a literal prompt no person
        typed, such as ``external_work``. The turn is then recorded with that
        origin instead of as the user's own input.

        ``admission``, when given, is called immediately before a new turn is
        submitted to the provider. An exception it raises proves that nothing
        was submitted and surfaces as ``BrowserNotSubmittedError``.
        """
        send_stage("send_lock_wait")
        with self._thread_lock(thread_id):
            submission = {"started": False}
            try:
                return self._send(thread_id, body, start_only=start_only, automatic=automatic,
                                  preserve_text=preserve_text, literal=literal, submission=submission, recovery=recovery,
                                  completed_turn_id=completed_turn_id, coordination_delivery=coordination_delivery,
                                  accepted_input=accepted_input, provenance_label=provenance_label, admission=admission,
                                  agent_user_prompt=agent_user_prompt, input_origin=input_origin,
                                  silent_completion=silent_completion)
            except BrowserBusyError:
                raise
            except Exception as exc:
                if coordination_delivery:
                    token, batch = coordination_delivery
                    with self.lock:
                        pending = self.delivery_inflight.get(thread_id)
                        if pending and pending['token'] == token:
                            self.delivery_inflight.pop(thread_id, None)
                    if submission['started']:
                        self.message_delivery.failed(token, batch, str(exc))
                message = body.get("message", "")
                ordinary_input = isinstance(message, str) and not message.lstrip().startswith("/")
                # Commands can have effects before turn/start. Ordinary input
                # is retryable only while neither start nor steer was attempted.
                if (automatic or ordinary_input) and not submission["started"]:
                    with self.lock:
                        if self.active.get(thread_id) is None:
                            self.active.pop(thread_id, None)
                    raise BrowserNotSubmittedError(str(exc)) from exc
                raise

    def _send(self, thread_id: str, body: dict, *, start_only: bool, automatic: bool,
              preserve_text: bool, submission: dict, literal: bool = False, recovery=None, completed_turn_id: str | None = None,
              coordination_delivery=None, accepted_input=None, provenance_label: str | None = None,
              admission=None, agent_user_prompt=False, input_origin: str | None = None,
              silent_completion: bool = False) -> dict:
        if input_origin is not None and input_origin not in notification_policy.AUTOMATIC_ORIGINS:
            raise CoordinationError("Unsupported input origin.")
        # A new user turn must not overtake deferred completion/disconnect
        # bookkeeping and then be overwritten by that older state.
        if "quiet" in body and not isinstance(body["quiet"], bool):
            raise CoordinationError("Quiet must be true or false.")
        mark_quiet = body.get("quiet") is True
        send_stage("persistence_barrier")
        with self.store._writer.measure_request("send.persistence_barrier"):
            ordinary_input = not (automatic or recovery or start_only or coordination_delivery or completed_turn_id)
            self._await_persistence(thread_id, before_input=ordinary_input)
        send_stage("input")
        message, images = message_images(body)
        if literal or preserve_text or body.get("mentions"):
            message = body["message"]  # Selected ranges refer to the untrimmed composer text.
        compact = compact_command(message)
        # The queue starts a deferred /compact after its turn (start_only).
        # Deliveries, wakes, recoveries and literal text never run it.
        if compact and (literal or automatic or recovery or coordination_delivery or completed_turn_id is not None):
            raise BrowserNotSubmittedError("Send /compact directly when the conversation is idle.")
        mentions = [] if compact else thread_mentions(message, body, self)
        source_window = window_id(body.get("windowId"))
        expected_turn = body.get("expectedTurnId")
        if "expectedTurnId" in body:
            expected_turn = self._text(expected_turn, "Expected turn ID", 200)
        with self._thread_lock(thread_id):
            send_stage("preflight")
            from .desktop_runtime import _OWNED_DATABASES
            owned = self.store._database_identity in _OWNED_DATABASES
            unsafe_epoch = self.store._writer.search_unsafe_epoch
            steer_cache = getattr(self, "_steer_preflight_cache", None)
            if steer_cache is None:
                steer_cache = self._steer_preflight_cache = {}
            with self.lock:
                self.last_used[thread_id] = time.monotonic()
                pre_loaded = thread_id in self.loaded
                pre_active_turn = self.active.get(thread_id)
            cached_preflight = (
                steer_cache.get((thread_id, expected_turn))
                if (
                    owned
                    and ordinary_input
                    and expected_turn is not None
                    and pre_loaded
                    and pre_active_turn == expected_turn
                )
                else None
            )
            if cached_preflight is not None and cached_preflight[0] == unsafe_epoch:
                record = dict(cached_preflight[1])
                thread_attention = "now"
                thread_snoozed = False
                has_active_review = False
                has_review_steps = False
                wake_dirty = False
            else:
                with self.store.reading(), self.store._connection() as preflight_db:
                    session_row = preflight_db.execute(
                        """SELECT b.*,
                                  (SELECT attention FROM work_threads WHERE thread_id = b.thread_id) AS _thread_attention,
                                  (SELECT snoozed_until IS NOT NULL FROM work_threads WHERE thread_id = b.thread_id) AS _thread_snoozed,
                                  (EXISTS (SELECT 1 FROM review_runs WHERE owner_id = b.thread_id AND state IN ('active', 'creating'))
                                   OR EXISTS (SELECT 1 FROM review_runs WHERE critic_id = b.thread_id AND state IN ('active', 'creating'))) AS _has_active_review,
                                  EXISTS (SELECT 1 FROM review_steps WHERE actor_id = b.thread_id LIMIT 1) AS _has_review_steps,
                                  EXISTS (SELECT 1 FROM browser_inbox_wake w WHERE w.thread_id = b.thread_id
                                          AND (w.paused != 0 OR w.dispatching != 0 OR w.error IS NOT NULL OR w.pause_kind IS NOT NULL
                                               OR w.wake_message_id IS NOT NULL OR w.recovery_turn_id IS NOT NULL
                                               OR w.retry_count != 0 OR w.retry_at IS NOT NULL OR w.paused_at IS NOT NULL
                                               OR w.reconciled_turn_id IS NOT NULL OR w.recovery_after_message_id != 0)) AS _wake_dirty
                           FROM browser_sessions b WHERE b.thread_id = ?""",
                        (thread_id,),
                    ).fetchone()
                record = self._record_from_row(thread_id, session_row)
                thread_attention = record.pop("_thread_attention", None)
                thread_snoozed = bool(record.pop("_thread_snoozed", 0))
                has_active_review = bool(record.pop("_has_active_review", 0))
                has_review_steps = bool(record.pop("_has_review_steps", 0))
                wake_dirty = bool(record.pop("_wake_dirty", 0))
                if (
                    owned
                    and not record["archived"]
                    and thread_attention == "now"
                    and not thread_snoozed
                    and not has_active_review
                    and not has_review_steps
                    and not wake_dirty
                    and pre_active_turn
                    and self.store._writer.search_unsafe_epoch == unsafe_epoch
                ):
                    if len(steer_cache) >= 1024:
                        steer_cache.clear()
                    steer_cache[(thread_id, pre_active_turn)] = (unsafe_epoch, dict(record))
            send_stage("eligibility")
            if automatic:
                # The wake worker has claimed the message durably. Closed is
                # organization, while Stop/failure/queued user input remain gates.
                if not self.inbox_wake.can_submit(thread_id):
                    raise BrowserBusyError("Inbox wake paused or the conversation is no longer idle.")
            elif thread_attention == "archived":
                raise CoordinationError("Reopen this thread before sending a message.")
            if compact:
                with self.lock:
                    if thread_id in self.active or expected_turn:
                        raise BrowserBusyError("Wait for the active turn to finish, or stop it before compacting.")
                if has_active_review:
                    raise BrowserBusyError("Wait for the active turn to finish, or stop it before compacting.")
            if not automatic and not recovery and has_active_review and self.reviews.cancel(thread_id, reason="New input superseded this review.", state="superseded"):
                expected_turn = None
            if (not compact and ordinary_input and not literal and not images and message.lstrip().startswith("/")
                    and message.split()[0].lower() in SETTINGS_COMMANDS):
                # A settings command changes saved session state only, like the
                # model and permission pickers. It needs neither the provider's
                # thread loaded nor its transcript; _change_settings recovers a
                # missed completion itself when the thread still appears active.
                return self._command(thread_id, message)
            loaded = thread_id in self.loaded
            was_archived = bool(record["archived"])
            send_stage("resume")
            self._resume_thread(thread_id, record)
            with self.lock:
                believed_running = thread_id in self.active
                observed_turn = self.active.get(thread_id)
            # Codex checks the expected turn on the steering RPC itself. A
            # matching explicit target needs no second native round trip to
            # copy the whole transcript. Ambiguous outcomes still cannot retry.
            targeted_steer = (record["client"] == "codex" and expected_turn and expected_turn == observed_turn
                              and not automatic and not recovery and completed_turn_id is None
                              and not message.lstrip().startswith("/"))
            continuation = body.get("continueAfterTurnId")
            send_stage("reconcile")
            reconciled = not loaded or (believed_running and not targeted_steer) or continuation is not None
            if reconciled:
                with self.store._writer.measure_request("send.reconcile_history"):
                    if record["client"] == "codex" and continuation is None:
                        # Resume has already run under the conversation lock.
                        # Reconcile the native transcript and missed completion
                        # without constructing the discarded UI detail response.
                        with self.lock:
                            revision = self.turn_revisions.get(thread_id, 0)
                        thread = self._read_thread(thread_id, copy_result=False)
                        self._reconcile_turn(thread_id, thread, revision)
                    else:
                        native_detail = self.read(thread_id)
                        if continuation is not None:
                            self._check_failed_turn(thread_id, continuation, native_detail["thread"])
                    if record["client"] == "codex":
                        # A committed turn/start can be delivered after a crash.
                        # Save any turns discovered outside Ribbon Field first.
                        self._await_persistence(thread_id, before_input=True)
            send_stage("turn_validation")
            if reconciled or was_archived:
                record = self._record(thread_id)
            if recovery:
                recovery()
            if automatic and not self.inbox_wake.can_submit(thread_id):
                raise BrowserBusyError("Inbox wake paused or the conversation is no longer idle.")
            if automatic and thread_attention == "archived":
                # Work queued before a subsequent Close is retained; reopen if
                # it is now eligible to run. A stopped/uncertain wake cannot get here.
                self.store.threads.update(thread_id, attention="now")
            if compact:
                return self._compact(thread_id, compact, record, source_window)
            command = (
                self._command(thread_id, message, reconciled_session=record)
                if message and not images and not literal and message.lstrip().startswith("/")
                else None
            )
            if command is not None:
                return command
            completion_handoff = False
            if completed_turn_id is not None:
                with self.store.reading():
                    completed_turn = self.store.threads.get(thread_id, history=False)
                    stopped = self.store.threads.stop_requested(thread_id, completed_turn_id)
                completion = completed_turn["turn_completion"] or {}
                completion_handoff = (expected_turn in {None, completed_turn_id}
                                      and completed_turn_id == completed_turn["turn_id"]
                                      and not completed_turn["turn_active"] and not stopped
                                      and completion.get("status") == "completed")
                if not completion_handoff:
                    raise BrowserTurnChangedError("The attempted turn did not complete successfully or is no longer current. Your message was not sent.")
            with self.lock:
                candidate_turn_id = self.active.get(thread_id)
            blocking_review_stage = (
                self.reviews.stage_for(thread_id, candidate_turn_id)
                if not automatic and candidate_turn_id and has_review_steps
                else None
            )
            with self.lock:
                turn_id = self.active.get(thread_id)
                if continuation is not None and (turn_id or expected_turn):
                    raise BrowserBusyError("A newer turn is active. Review its progress before continuing.")
                if not automatic and turn_id and (
                    blocking_review_stage if turn_id == candidate_turn_id else (has_review_steps and self.reviews.stage_for(thread_id, turn_id))
                ):
                    raise BrowserBusyError("The previous review turn is still stopping. Wait for it to stop, then send your update again.")
                if (start_only or automatic) and thread_id in self.active:
                    raise BrowserBusyError("A turn is already running. The queued message was not sent as steering.")
                if expected_turn is not None and expected_turn != turn_id:
                    if not completion_handoff or thread_id in self.active:
                        raise BrowserTurnChangedError("The active turn changed or finished. Your draft was not sent; send it again to continue.")
                if thread_id in self.active and not turn_id:
                    raise BrowserBusyError("The turn is starting. Wait a moment before steering.")
                if not turn_id:
                    self.active[thread_id] = None
            send_stage("prepare_input")
            text = provider_message(message, mentions)
            if provenance_label:
                # The provider text ends with the label, after any references.
                text = label_automatic_prompt(text, provenance_label)
            inputs = ([{"type": "text", "text": text}] if message else [])
            if observation := application_context.encoded(body):
                inputs.append(application_context.provider_part(observation))
            inputs.extend({"type": "image", "url": image["url"]} for image in images)
            send_stage("dispatch_context")
            dispatch_context = self.dispatch.prepare_context(thread_id)
            if dispatch_context:
                inputs.insert(0, {"type": "text", "text": dispatch_context["text"]})
            params = {"threadId": thread_id, "input": inputs}
            if record["client"] == "kimi" and body.get("requestId"):
                params["requestId"] = body["requestId"]
            if accepted_input is not None:
                if turn_id:
                    self._load_history_unlocked(thread_id)
                with self.lock:
                    prior_turn = next((turn for turn in reversed(self.histories.get(thread_id, {}).get("turns", []))
                                       if turn.get("id") == turn_id), {}) if turn_id else {}
                    after_item = next((item["id"] for item in reversed(prior_turn.get("items", []))
                                       if item.get("type") == "userMessage"), None)
                accepted_input.update(message=message, imageCount=len(images), afterItemId=after_item)
            if turn_id:
                # The server checks this too, covering completion during the RPC.
                with self.lock:
                    self.starting_notification_context[thread_id] = {"origin": "user", "owner_thread_id": thread_id}
                try:
                    with self.navigation.sending(thread_id, source_window):
                        send_stage("provider_steer")
                        with self.store._writer.measure_request("send.provider_steer"):
                            submission["started"] = True
                            result = self._rpc(thread_id).request("turn/steer", {**params, "expectedTurnId": turn_id})
                except ProviderCommandRejected as error:
                    raise BrowserNotSubmittedError(str(error)) from error
                except CoordinationError as error:
                    # These provider responses explicitly mean no input was
                    # submitted. Disconnects, timeouts and ambiguous native
                    # acknowledgements retain their uncertain outcome.
                    if str(error) in {
                        "no active turn to steer",
                        "Active turn mismatch.",
                        "The active Claude turn changed or finished. Your message was not sent.",
                        "The active Muse turn changed or finished. Your message was not sent.",
                        "The active Antigravity turn changed or finished. Your message was not sent.",
                    }:
                        raise BrowserTurnChangedError(str(error), attempted_turn_id=turn_id) from error
                    raise
                finally:
                    with self.lock:
                        self.starting_notification_context.pop(thread_id, None)
                send_stage("confirm_steer")
                self.dispatch.confirm_context(thread_id, dispatch_context)
                self._record_accepted_input(
                    thread_id,
                    turn_id,
                    {"origin": "user", "owner_thread_id": thread_id},
                    user_input=True,
                    publish_changed=True,
                    active_steer_clean=(thread_attention == "now" and not thread_snoozed and not wake_dirty),
                    quiet=mark_quiet,
                )
                if (
                    owned
                    and not record["archived"]
                    and thread_attention == "now"
                    and not thread_snoozed
                    and not has_active_review
                    and not has_review_steps
                    and not wake_dirty
                    and turn_id
                    and self.store._writer.search_unsafe_epoch == unsafe_epoch
                ):
                    if len(steer_cache) >= 1024:
                        steer_cache.clear()
                    steer_cache[(thread_id, turn_id)] = (unsafe_epoch, dict(record))
                if accepted_input is not None:
                    accepted_input["turnId"] = turn_id
                return application_context.authored_event(result) if observation else result
            if record["model"]:
                params["model"] = record["model"]
            params["cwd"] = record["cwd"]
            if record["effort"]:
                params["effort"] = record["effort"]
            if record["client"] == "codex" and record["service_tier"]:
                params["serviceTier"] = record["service_tier"]
            send_stage("provider_options")
            params.update(self._permission_options(record, turn=True))
            try:
                if input_origin:
                    context = {"origin": input_origin, "owner_thread_id": thread_id,
                               "silent_requested": silent_completion}
                elif provenance_label == SCHEDULED_PROMPT_LABEL:
                    context = {"origin": "schedule", "owner_thread_id": thread_id}
                elif automatic or recovery:
                    context = notification_policy.automatic_context(self.store, thread_id)
                else:
                    context = {"origin": "user", "owner_thread_id": thread_id}
                with self.lock:
                    self.starting_notification_context[thread_id] = context
                with self.navigation.sending(thread_id, source_window):
                    rpc = self._rpc(thread_id)
                    if coordination_delivery:
                        token, batch = coordination_delivery
                        source_uuid = str(uuid.uuid4()) if record["client"] == "claude" else None
                        if source_uuid:
                            params["_coordination_input_id"] = source_uuid
                        self.message_delivery.attempted(token, batch, boundary_id=source_uuid)
                        if record['client'] == 'antigravity':
                            params['_coordination_delivery'] = True
                        with self.lock:
                            self.delivery_inflight[thread_id] = {'token': token, 'batch': batch, 'turn_id': None}
                    if record["client"] == "antigravity" and context["origin"] != "user":
                        # Antigravity stages Stoic conversation sync itself; a
                        # machine origin keeps the turn out of that upload.
                        params.setdefault("_input_origin", context["origin"])
                    if agent_user_prompt and record["client"] == "antigravity":
                        # Retained older transports also recognize the consent guard.
                        params["_coordination_delivery"] = True
                        params["_input_origin"] = "thread_create"
                    if admission is not None:
                        admission()
                    submission["started"] = True
                    try:
                        # Per provider, so a cold-start tail is attributable (bounded: five clients).
                        send_stage("provider_start")
                        with self.store._writer.measure_request("send.provider_start"), \
                                self.store._writer.measure_request("send.provider_start." + record["client"]):
                            result = rpc.request("turn/start", params)
                    except ProviderCommandRejected:
                        submission["started"] = False
                        raise
                    send_stage("provider_response")
                    if coordination_delivery:
                        native_turn = result.get('turn', {}).get('id')
                        self.message_delivery.bind(token, native_turn)
                        if record['client'] == 'codex':
                            self.message_delivery.submitted(thread_id, token, batch,
                                evidence='turn_start_response', provider_turn_id=native_turn)
                if record["client"] == "codex":
                    # Codex accepts these explicit sticky permission overrides
                    # with the turn, or rejects admission with a native error.
                    self.execution.observe_permissions(thread_id, {**record, "permission_mode_effective": record["permission_mode"]})
                    self.execution.capture(thread_id, turn_id=result["turn"]["id"], accepted_input=True)
            except Exception:
                with self.lock:
                    self.active.pop(thread_id, None)
                raise
            finally:
                with self.lock:
                    self.starting_notification_context.pop(thread_id, None)
            if result.get("model"):
                self._capture_settings(thread_id, result)
            send_stage("confirm_start")
            self.dispatch.confirm_context(thread_id, dispatch_context)
            with self.lock:
                # A fast completed event may arrive before the request response.
                if thread_id in self.active:
                    self.active[thread_id] = result["turn"]["id"]
            # Some app-server versions omit input items from turn/started.
            send_stage("accepted_input")
            self._record_accepted_input(thread_id, result["turn"]["id"], context,
                                        user_input=not automatic and not recovery and not input_origin,
                                        original_request=message or "\n".join("[Image]" for _ in images),
                                        publish_changed=True, quiet=mark_quiet)
            if accepted_input is not None:
                accepted_input["turnId"] = result["turn"]["id"]
            return application_context.authored_event(result) if observation else result

    def _apply_accepted_input_db(
        self,
        db,
        thread_id,
        turn_id,
        context,
        *,
        user_input,
        original_request=None,
        active_steer_clean=False,
        quiet=False,
        origin=None,
    ):
        from .desktop_runtime import _OWNED_DATABASES
        # Composer input and a quiet send come from the user, also when the
        # acknowledgement commits on a worker thread without a bound origin.
        origin = origin if origin and origin[0] != "system" else ("human", "app", None)
        audited = self.store.threads.audited_state(db, thread_id) if quiet or user_input else None
        if quiet:
            db.execute("UPDATE work_threads SET quiet = 1 WHERE thread_id = ? AND quiet = 0", (thread_id,))
        owned = self.store._database_identity in _OWNED_DATABASES
        recorded_turns = getattr(self, "_recorded_user_turns", None)
        if recorded_turns is None:
            recorded_turns = self._recorded_user_turns = set()
        turn_pair = (thread_id, turn_id)
        if not (
            owned
            and active_steer_clean
            and original_request is None
            and context.get("origin") == "user"
            and context.get("owner_thread_id") == thread_id
            and turn_pair in recorded_turns
        ):
            self.store.threads.remember_notification_context(thread_id, turn_id, context, connection=db)
            if context.get("origin") == "user" and context.get("owner_thread_id") == thread_id and turn_id:
                if len(recorded_turns) >= 4096:
                    recorded_turns.clear()
                recorded_turns.add(turn_pair)
        now = self.store.clock()
        if user_input:
            pending_closes = getattr(self.store, "_pending_close_threads", None)
            if not (owned and pending_closes is not None and thread_id not in pending_closes):
                from .thread_control import cancel_pending
                cancel_pending(db, thread_id, now)
                if pending_closes is not None:
                    pending_closes.discard(thread_id)
            if original_request is not None:
                req = original_request.strip()[:100000]
                auto_title = " ".join(req.split())[:100]
                db.execute(
                    """UPDATE work_threads SET
                        attention = CASE WHEN attention = 'later' THEN 'now' ELSE attention END,
                        snoozed_until = CASE WHEN attention = 'later' OR (attention = 'now' AND snoozed_until IS NOT NULL) THEN NULL ELSE snoozed_until END,
                        updated_at = CASE WHEN attention = 'later' OR (attention = 'now' AND snoozed_until IS NOT NULL) THEN ? ELSE updated_at END,
                        original_request = CASE WHEN original_request = '' THEN ? ELSE original_request END,
                        title = CASE WHEN original_request = '' AND title_source = 'auto' AND title IN ('New session', 'New thread') THEN ? ELSE title END
                       WHERE thread_id = ?
                         AND (attention = 'later' OR (attention = 'now' AND snoozed_until IS NOT NULL) OR original_request = '')""",
                    (now, req, auto_title, thread_id),
                )
            elif not (owned and active_steer_clean):
                db.execute(
                    """UPDATE work_threads SET attention = 'now', snoozed_until = NULL, updated_at = ?
                       WHERE thread_id = ? AND (attention = 'later' OR (attention = 'now' AND snoozed_until IS NOT NULL))""",
                    (now, thread_id),
                )
            if owned and active_steer_clean:
                self.inbox_wake.checked_pauses.pop(thread_id, None)
            else:
                self.inbox_wake.resume(thread_id, connection=db)
        if audited is not None:
            self.store.threads.record_state_change(db, thread_id, audited, origin=origin,
                                                   reason="quiet_message" if quiet else "message_accepted")
        db.execute("UPDATE browser_sessions SET updated_at=? WHERE thread_id=?", (time.time(), thread_id))

    def _record_accepted_input(
        self,
        thread_id,
        turn_id,
        context,
        *,
        user_input,
        original_request=None,
        publish_changed=False,
        active_steer_clean=False,
        quiet=False,
    ):
        # These state changes all describe the same provider acknowledgement.
        # Commit them together before publishing browser/changed.
        after = (lambda: self._publish("browser/changed", {"threadId": thread_id})) if publish_changed else None
        origin = CHANGE_ORIGIN.get()
        if self.submissions.defer_db_effect(
            lambda db: self._apply_accepted_input_db(
                db,
                thread_id,
                turn_id,
                context,
                user_input=user_input,
                original_request=original_request,
                active_steer_clean=active_steer_clean,
                quiet=quiet,
                origin=origin,
            ),
            after_commit=after,
        ):
            return
        with self.store.database_operation("send.record_accepted_input"), self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._apply_accepted_input_db(
                db,
                thread_id,
                turn_id,
                context,
                user_input=user_input,
                original_request=original_request,
                active_steer_clean=active_steer_clean,
                quiet=quiet,
                origin=origin,
            )
        if after is not None:
            after()

    def interrupt(self, thread_id: str) -> dict:
        if self.reviews.cancel(thread_id):
            return {"review_cancelled": True}
        with self._thread_lock(thread_id):
            self._record(thread_id)
            with self.lock:
                turn_id = self.active.get(thread_id)
            if not turn_id:
                raise CoordinationError("This session has no running turn to stop yet.")
            self.store.threads.request_stop(thread_id, turn_id)
            self.inbox_wake.pause(thread_id, "You stopped the turn. Send a message to continue.", kind="stop")
            self.queue.pause(thread_id, "You stopped the turn. Resume queued messages when ready.")
            return self._rpc(thread_id).request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})

    def update(self, thread_id: str, body: dict) -> dict:
        with self._thread_lock(thread_id):
            self._await_persistence(thread_id)
            record = self._record(thread_id)
            if {"system_instructions", "primary_agent", "instruction_binding"}.intersection(body):
                raise CoordinationError("A thread's system instructions and primary agent are fixed when it is created. "
                                        "Start a new thread to use different ones.")
            if {"model", "effort", "yolo", "service_tier", "permission_mode"}.intersection(body):
                record = self._change_settings(thread_id, body)
            if "name" in body:
                name = self._text(body["name"], "Session name", 160)
                self._rpc(thread_id).request("thread/name/set", {"threadId": thread_id, "name": name})
                with self.store._connection() as connection:
                    connection.execute("UPDATE browser_sessions SET name = ? WHERE thread_id = ?", (name, thread_id))
                self.store.threads.update(thread_id, title=name)
                if thread_id in self.loaded:
                    self.store.register(session_id=thread_id, client=record["client"], cwd=record["cwd"], name=name)
            if "archived" in body:
                archived = body["archived"]
                if not isinstance(archived, bool):
                    raise CoordinationError("Archived must be true or false.")
                with self.lock:
                    if thread_id in self.active:
                        raise BrowserBusyError("Stop the running turn before archiving this session.")
                if archived != bool(record["archived"]):
                    if archived:
                        self.queue.pause(thread_id, "The thread closed. Reopen it to resume queued messages.")
                    if archived:
                        self._archive_provider_thread(thread_id)
                    else:
                        self._rpc(thread_id).request("thread/unarchive", {"threadId": thread_id})
                    with self.store._connection() as connection:
                        connection.execute("UPDATE browser_sessions SET archived = ? WHERE thread_id = ?", (int(archived), thread_id))
                    if archived:
                        with self.lock:
                            self.loaded.discard(thread_id)
                        self.store.end_session(thread_id)
                self.store.threads.update(thread_id, attention="archived" if archived else "now")
            self._publish("browser/changed", {"threadId": thread_id})
            return self._record(thread_id)

    def answer(self, thread_id: str, key: str, body: dict) -> dict:
        self._record(thread_id)
        rpc = self._rpc(thread_id)
        projection = getattr(self, "projection", None)
        projection_lock = projection.projection_lock if projection is not None else nullcontext()
        with projection_lock, self.lock:
            request = self.requests.get(key)
            if not request or request["params"].get("threadId") != thread_id:
                raise CoordinationError("This request is no longer pending in this session.")
            if key in self._answers_in_flight:
                raise BrowserBusyError("An answer to this request is already being submitted.")
            method, params = request["method"], request["params"]
            request_id = request["id"]
            decision = body.get("decision")
            if method != "item/tool/requestUserInput" and not isinstance(decision, str):
                raise CoordinationError("Choose an approval decision.")
            unsupported = False
            if method in {"item/commandExecution/requestApproval", "item/fileChange/requestApproval"}:
                allowed = params.get("availableDecisions") or ["accept", "acceptForSession", "decline", "cancel"]
                if decision not in allowed or decision not in {"accept", "acceptForSession", "decline", "cancel"}:
                    raise CoordinationError("Choose an available approval decision.")
                result = {"decision": decision}
            elif method == "item/permissions/requestApproval":
                if decision not in {"accept", "decline"}:
                    raise CoordinationError("Choose allow or decline.")
                result = {"permissions": params["permissions"] if decision == "accept" else {}, "scope": "turn"}
            elif method == "item/tool/requestUserInput" and decision == "cancel" and params.get("allowCancel"):
                result = {"decision": "cancel"}
            elif method == "item/tool/requestUserInput":
                answers = body.get("answers")
                questions = params.get("questions", [])
                if not isinstance(answers, dict) or set(answers) != {q["id"] for q in questions} or any(
                    not isinstance(a, dict) or not isinstance(a.get("answers"), list) or
                    not a["answers"] or any(not isinstance(s, str) or not s.strip() for s in a["answers"])
                    for a in answers.values()
                ):
                    raise CoordinationError("Answer each question before submitting.")
                result = {"answers": answers}
            elif method == "mcpServer/elicitation/request":
                if decision not in {"accept", "decline", "cancel"}:
                    raise CoordinationError("Choose an elicitation decision.")
                result = {"action": decision, "content": body.get("content") if decision == "accept" else None}
            else:
                if decision != "cancel":
                    raise CoordinationError("This request type is unsupported; cancel it to continue.")
                unsupported = True
                result = None
            self._answers_in_flight.add(key)
        try:
            message = {"id": request_id, "result": result}
            if unsupported:
                message = {"id": request_id, "error": {"code": -32601, "message": "Request not supported by Ribbon Field UI."}}
            if projection is not None and isinstance(rpc, (CodexRPC, ClaudeRPC)):
                # The retained transport settles the exact request together
                # with its written receipt, including on acknowledgement loss.
                rpc.write(message, answer_key=key)
            else:
                rpc.write(message)
                with projection_lock, self.lock:
                    if self.requests.pop(key, None) is not None:
                        self.execution.capture(thread_id)
                self._publish("browser/requests", {"threadId": thread_id})
        finally:
            with self.lock:
                self._answers_in_flight.discard(key)
        if rpc is self.kimi and not self.pending_requests(thread_id):
            self.queue.wake()
        return {}

    def close(self) -> None:
        with self.changed:
            if self.closed:
                return
            if self.retain_transport_on_close and hasattr(self, "projection"):
                self.runtime_handover = self.transport_handover = True
            self.closed = True
            self.changed.notify_all()
            with self.events_changed:
                self.events_changed.notify_all()
        try:
            self._close_components()
        finally:
            if getattr(self.store, "_transcript_store", None) is not None:
                self.store._transcript_store.close()
            if getattr(self.store, "_search_store_instance", None) is not None:
                self.store._search_store_instance.close()
            if self.database_checkpoint is not None:
                self.database_checkpoint.close()
            close_idle = getattr(self.store, "close_idle_connections", None)
            if callable(close_idle):
                close_idle()

    def _close_components(self) -> None:
        if self.search_index_worker is not None:
            self.search_index_worker.join()
        self.external_history_reader.shutdown()
        projection = getattr(self, "projection", None)
        if projection is not None:
            projection.stopped.set()
            if projection.worker is not None:
                projection.worker.join(timeout=5)
        self.residency_stopped.set()
        if self.residency_worker is not None:
            self.residency_worker.join(timeout=6)
        self.classifier.close()
        self.watchdog.close()
        self.reviews.close()
        self.dispatch.close()
        self.event_subscriptions.close()
        self.sidecars.close()
        self.inbox_wake.close()
        self.external_work.close()
        self.rpc.close()
        self.claude.close()
        self.antigravity.close()
        self.kimi.close()
        self.muse.close()
        self.schedules.close()
        for thread_id in list(self.loaded):
            if self.loaded_clients.get(thread_id) != "codex" and not getattr(self, "transport_handover", False):
                self._event({"method": "thread/closed", "params": {"threadId": thread_id}})
        self.queue.close()
        # Streaming outputs are published as checkpoints the next runtime continues or finishes.
        self.checkpoint_streaming_outputs()
        self._abandon_outputs()
        with self.history_lock:
            if self.history_rpc is not None:
                self.history_rpc.close()
                self.history_rpc = None
        if projection is not None:
            projection.flush_publications()
        self.shutdown_report = self.persistence.close(deadline=self.shutdown_deadline,
                                                      diagnostics=self._writer_diagnostics)
        if getattr(self.store, "conversation_barrier", None) is self.conversation_barrier:
            del self.store.conversation_barrier
        self.execution.close()
        if getattr(self.store, "_transcript_store", None) is not None:
            self.store._transcript_store.close()
        if getattr(self.store, "_search_store_instance", None) is not None:
            self.store._search_store_instance.close()
