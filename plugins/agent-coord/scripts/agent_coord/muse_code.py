"""Native Muse Session Protocol adapter, tested against Muse Code 1.4.28.

Muse owns execution, sandboxing and native history. One host per conversation
isolates cancellation and the host-wide sandbox. No model API or SDK dependency.
"""
from __future__ import annotations

from . import application_context
from .output_retention import (RETAINED_CHARACTERS, RETENTION_FIELD, OutputAccumulator, apply_display,
                               bounded_display, finished_display, is_display, mark_stored, retain_item,
                               retention_record)
from .history_persistence import read_history

import copy
import json
import logging
import os
from pathlib import Path
import queue
import shlex
import shutil
import threading
import time
import uuid

from .acp import (
    ACPConnection,
    ACPError,
    MUSE_ESCALATION_NOTE,
    accepts_keyword,
    reconcile_replayed_history,
    run_or_capture_write,
    strip_coordination_preamble,
    transport_handover_active,
)
from .native_prompt import NativePromptState
from .context import client_environment, coordination_bootstrap
from . import instruction_bindings
from .muse_items import apply_native_delta, native_item_view
from .muse_setup import (SCHEMA_FINGERPRINT, TESTED_VERSION, host_config, installed_version, resolve_runtime,
                         supports_native_compaction)
from .muse_usage import MuseUsage
from .provider_transport import ProviderCommandRejected
from .store import CoordinationError
from .permission_modes import legacy_mode


def command_id():
    """MSP commands require UUIDv7, including on Python versions before 3.14."""
    value = (int(time.time() * 1000) << 80) | (uuid.uuid4().int & ((1 << 76) - 1)) | (7 << 76)
    return str(uuid.UUID(int=(value & ~(3 << 62)) | (2 << 62)))


MUSE_OUTPUT_FIELDS = ("visibleOutput",)
# Muse's own automatic compaction waits until near its 1,007,997-token window, and
# every turn re-reads the whole context from the subscription allowance. Ribbon
# Field compacts after an ordinary completed turn at or above this occupancy.
DEFAULT_MUSE_AUTO_COMPACT_TOKENS = 400_000
AUTO_COMPACT_ENVIRONMENT = "AGENT_COORD_MUSE_AUTO_COMPACT_TOKENS"
# A compaction without a terminal item by then is settled as failed, so held
# input never waits on a host that stopped reporting.
COMPACTION_TIMEOUT_SECONDS = 900.0


def auto_compact_threshold():
    """Context tokens that trigger automatic compaction after a turn; 0 disables it."""
    raw = os.environ.get(AUTO_COMPACT_ENVIRONMENT, "").strip().replace("_", "")
    if not raw:
        return DEFAULT_MUSE_AUTO_COMPACT_TOKENS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_MUSE_AUTO_COMPACT_TOKENS


# SessionHistory modes that serve folded items (inline items or a view snapshot).
FOLDED_HISTORY_MODES = frozenset({"inline", "snapshot", "anchoredSnapshot"})


def item_key(turn_id, item_id) -> str:
    """The adapter's key for a native item: an item id names one item within its turn.

    Muse mints item ids per item (task, message or event ids), so the turn scope only
    guards against a host that reuses an id across overlapping turns (agent-coord-segk).
    """
    return f"{turn_id}/{item_id}"


def scoped_items(saved: dict) -> dict:
    """Saved native items keyed by turn and item, accepting the earlier item-only keys."""
    scoped = {}
    for key, native in (saved or {}).items():
        if isinstance(native, dict) and native.get("itemId") and native.get("turnId"):
            key = item_key(native["turnId"], native["itemId"])
        scoped[key] = native
    return scoped


OUTPUT_PUBLISH_SECONDS = 0.1
# Shown as a tool result when an item has no visible output.
MUSE_FALLBACK_FIELDS = ("failureReason", "fallbackText")


def retain_native_output(native: dict, accumulator: OutputAccumulator | None, store=None, writer_factory=None):
    """Bound a native Muse item's output fields (agent-coord-0c5i).

    Returns the item to keep and the accumulator that continues its stream, if
    any. ``store(item_id, text)`` writes a finished item's complete output.
    An unfinished snapshot that carries its output is authoritative: the
    stream restarts from it unless it is exactly what already streamed. A
    snapshot marked ``truncated`` carries a preview: the stream, not the
    preview, is the complete output.
    """
    finished = native.get("status") not in {None, "inProgress"}
    value = native.get("visibleOutput")
    preview = bool(native.get("truncated"))
    if preview and isinstance(value, str) and accumulator is not None and accumulator.total:
        if finished:
            streamed = accumulator.total
            _, streamed_record = finished_display(accumulator)
            accumulator = None
            display, record = bounded_display(value)
            record = record or retention_record(len(value), len(value), 0, None)
            if streamed_record is not None and "storedBytes" in streamed_record:
                mark_stored(record, streamed_record["storedBytes"], streamed_record["storedSha256"])
                record["storedCharacters"] = streamed
            native = {**native, "visibleOutput": display, RETENTION_FIELD: record}
        else:
            native = {**native}
            apply_display(native, "visibleOutput", *accumulator.render())
    elif finished:
        native = retain_item(native, None if preview else store, accumulator, fields=MUSE_OUTPUT_FIELDS)
        accumulator = None
    elif isinstance(value, str) and not is_display(native, value) and not preview:
        if accumulator is None or not accumulator.matches(value):
            if accumulator is not None:
                accumulator.abandon()
            accumulator = OutputAccumulator(writer_factory)
            accumulator.append(value)
        native = {**native}
        apply_display(native, "visibleOutput", *accumulator.render())
    elif accumulator is not None:
        native = {**native}
        apply_display(native, "visibleOutput", *accumulator.render())
    value = native.get("visibleOutput")
    if isinstance(value, str) and len(value) > RETAINED_CHARACTERS and not is_display(native, value):
        # A preview is shown shortened and described, so no later step takes the display for
        # raw output; it is not stored as a complete output.
        display, record = bounded_display(value)
        native = {**native, "visibleOutput": display, RETENTION_FIELD: record}
    # The tool result shows the first non-empty of these fields; only it is
    # described by the retention record and stored.
    shown = None if native.get("visibleOutput") else next(
        (field for field in MUSE_FALLBACK_FIELDS if native.get(field)), None)
    for field in MUSE_FALLBACK_FIELDS:
        text = native.get(field)
        if not isinstance(text, str) or len(text) <= RETAINED_CHARACTERS or is_display(native, text):
            continue
        if field == shown and RETENTION_FIELD not in native:
            native = retain_item(native, store if finished else None, None, fields=(field,))
        else:
            native = {**native, field: bounded_display(text)[0]}
    return native, accumulator


class _MuseReplayCollector:
    """Reconstruct completed turns from Muse session/resume, view/page, or replay streams."""

    def __init__(self, thread_id: str, item_converter, transcripts=None):
        self.thread_id = thread_id
        self.item_converter = item_converter
        # Replayed outputs are kept complete in the local transcript when one is supplied.
        self.transcripts = transcripts
        self._turn_order: list[str] = []
        self._turns: dict[str, dict] = {}
        # Native items by (turnId, itemId): an item id names one item within its turn
        # (agent-coord-segk). ``_owners`` routes an item/delta, which names only the item.
        self._native_items: dict[tuple[str, str], dict] = {}
        self._owners: dict[str, str] = {}
        # Streamed tool output accumulates with a bounded display (agent-coord-0c5i).
        self._outputs: dict[tuple[str, str], OutputAccumulator] = {}
        # Turns a turn/completed (event or session record) settled.
        self._settled: set[str] = set()
        # Turns the resume reports still running or queued; never settled by inference.
        self._open: set[str] = set()
        # The terminal session/resume restates for its last turn (MSP ``lastTurn``).
        self._last_turn: dict | None = None
        # Whether a folded history (inline items or a snapshot) was served. Its items
        # carry no turn terminal, so the turns it names are settled by inference.
        self._folded = False

    def _ensure_turn(self, turn_id: str) -> dict:
        turn = self._turns.get(turn_id)
        if turn is None:
            turn = {"id": turn_id, "status": "inProgress", "items": []}
            self._turns[turn_id] = turn
            self._turn_order.append(turn_id)
        return turn

    @staticmethod
    def _convert_user_item(native: dict) -> dict | None:
        content: list[dict] = []
        raw_inputs = native.get("input") or native.get("content")
        if isinstance(raw_inputs, list):
            for part in raw_inputs:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    raw_text = part.get("text", "")
                    cleaned = strip_coordination_preamble(raw_text)
                    if cleaned:
                        content.append({"type": "text", "text": cleaned})
                elif part.get("type") == "image":
                    url = part.get("url")
                    if not isinstance(url, str) or not url:
                        media_type = part.get("mediaType") or part.get("mimeType") or "image/png"
                        data = part.get("base64Data") or part.get("data") or ""
                        if data:
                            url = f"data:{media_type};base64,{data}"
                    if url:
                        content.append({"type": "image", "url": url})
        elif isinstance(native.get("text"), str):
            cleaned = strip_coordination_preamble(native["text"])
            if cleaned:
                content.append({"type": "text", "text": cleaned})
        if not content:
            return None
        return {
            "id": native.get("itemId") or str(uuid.uuid4()),
            "type": "userMessage",
            "content": content,
        }

    def observe_native_item(self, native: dict, *, fallback_turn_id: str | None = None) -> None:
        if not isinstance(native, dict) or not native.get("itemId"):
            return
        turn_id = native.get("turnId") or fallback_turn_id
        if not isinstance(turn_id, str) or not turn_id:
            return
        turn = self._ensure_turn(turn_id)
        key = (turn_id, native["itemId"])
        previous = self._native_items.get(key)
        if previous is not None and native.get("revision", 0) < previous.get("revision", 0):
            return
        if previous is not native:
            native, accumulator = retain_native_output(
                native, self._outputs.pop(key, None), self._store(turn_id),
                self._writer_factory(turn_id, native["itemId"]))
            if accumulator is not None:
                self._outputs[key] = accumulator
        stored = copy.deepcopy(native)
        stored["turnId"] = turn_id
        self._native_items[key] = stored
        self._owners[stored["itemId"]] = turn_id
        if stored.get("kind") == "userMessage":
            converted = self._convert_user_item(stored)
            if converted is None:
                return
        else:
            converted = self.item_converter(stored)
        existing_index = next(
            (idx for idx, old in enumerate(turn["items"]) if old.get("id") == converted["id"]),
            None,
        )
        if existing_index is None:
            turn["items"].append(converted)
        else:
            turn["items"][existing_index] = converted

    def _store(self, turn_id):
        transcripts, thread_id = self.transcripts, self.thread_id
        if transcripts is None:
            return None
        return lambda item_id, text: transcripts.store_output(thread_id, turn_id, item_id, text)

    def _writer_factory(self, turn_id, item_id):
        transcripts, thread_id = self.transcripts, self.thread_id
        if transcripts is None or not turn_id:
            return None
        return lambda: transcripts.output_writer(thread_id, turn_id, item_id, inline_flush=True)

    def observe_event(self, message: dict) -> None:
        if not isinstance(message, dict):
            return
        method = message.get("method")
        params = message.get("params") or {}
        if method == "turn/started":
            turn_id = params.get("turnId")
            if isinstance(turn_id, str) and turn_id:
                self._ensure_turn(turn_id)
        elif method in {"item/started", "item/updated", "item/completed"}:
            self.observe_native_item(params.get("item") or {}, fallback_turn_id=params.get("turnId"))
        elif method == "item/delta":
            item_id = params.get("itemId")
            key = (self._owners.get(item_id), item_id)
            native = self._native_items.get(key)
            if not native:
                return
            field = params.get("field", "text")
            if field == "output":
                field = "visibleOutput"
            if field == "visibleOutput":
                accumulator = self._outputs.get(key)
                if accumulator is None:
                    accumulator = self._outputs[key] = OutputAccumulator.resume(
                        native.get(field), native.get(RETENTION_FIELD),
                        self._writer_factory(native.get("turnId"), native["itemId"]))
                accumulator.append(params.get("delta", ""))
                if not accumulator.due():
                    return
                apply_display(native, field, *accumulator.render())
            elif not apply_native_delta(native, field, params.get("delta", "")):
                return
            self.observe_native_item(native, fallback_turn_id=native.get("turnId"))
        elif method == "turn/completed":
            turn_id = params.get("turnId")
            if not isinstance(turn_id, str) or not turn_id:
                return
            turn = self._ensure_turn(turn_id)
            status = {
                "completed": "completed",
                "failed": "failed",
                "cancelled": "interrupted",
            }.get(params.get("terminal"), "completed")
            turn["status"] = status
            self._settled.add(turn_id)
            error = (params.get("error") or {}).get("message") or params.get("reason")
            if error and status == "failed":
                turn["error"] = {"message": str(error)}

    def observe_resume_result(self, result: dict) -> None:
        """Fold a session/resume or session/read result.

        MSP 1.4.28 serves history as ``inline`` items or a ``snapshot`` of folded
        view state (SessionHistory); neither carries turn terminals and
        ``session.turns`` is null. Turns run outside Ribbon Field (``muse resume``,
        another MSP client) arrive only this way, so their turns are settled by
        inference in finalize(). ``none`` and unknown modes are paged by the caller.
        """
        if not isinstance(result, dict):
            return
        history = result.get("history") or {}
        for event in history.get("events") or []:
            self.observe_event(event)
        items = history.get("items")
        snapshot = history.get("snapshot")
        state = snapshot.get("state") if isinstance(snapshot, dict) else None
        if not isinstance(items, list) and isinstance(state, dict):
            items = state.get("items")
        if isinstance(state, dict):
            for ref in [state.get("activeTurn"), *(state.get("queuedTurns") or [])]:
                if isinstance(ref, dict) and isinstance(ref.get("turnId"), str):
                    self._open.add(ref["turnId"])
        if isinstance(items, list):
            self._folded = True
            for item in items:
                self.observe_native_item(item)
        session = result.get("session") or {}
        if isinstance(session.get("activeTurnId"), str) and session["activeTurnId"]:
            self._open.add(session["activeTurnId"])
        last = result.get("lastTurn")
        if isinstance(last, dict) and isinstance(last.get("turnId"), str) and last["turnId"]:
            self._last_turn = last
        for turn_record in session.get("turns") or []:
            if not isinstance(turn_record, dict):
                continue
            turn_id = turn_record.get("turnId") or turn_record.get("id")
            if not isinstance(turn_id, str) or not turn_id:
                continue
            for item in turn_record.get("items") or []:
                self.observe_native_item(item, fallback_turn_id=turn_id)
            terminal = turn_record.get("terminal") or turn_record.get("status")
            if terminal in {"completed", "failed", "cancelled", "interrupted"} and turn_id in self._turns:
                self._turns[turn_id]["status"] = (
                    "interrupted" if terminal in {"cancelled", "interrupted"} else terminal
                )
                self._settled.add(turn_id)

    def _infer_terminals(self, known_terminal) -> set[str]:
        """Settle the turns a folded history names; return those whose status is inferred.

        A folded turn the host does not report running or queued has ended. Its
        terminal is ``lastTurn``'s when that names it; otherwise ``completed``,
        the only terminal that leaves its items as recorded. A turn this
        conversation already recorded as ended keeps its recorded status.
        """
        inferred = set()
        if not self._folded:
            return inferred
        last = self._last_turn or {}
        for turn_id in self._turn_order:
            turn = self._turns[turn_id]
            if turn_id in self._settled or turn_id in self._open or turn["status"] != "inProgress":
                continue
            if turn_id in known_terminal:
                turn["status"] = None
                inferred.add(turn_id)
                continue
            terminal = last.get("terminal") if last.get("turnId") == turn_id else "completed"
            turn["status"] = {"failed": "failed", "cancelled": "interrupted"}.get(terminal, "completed")
            error = (last.get("error") or {}).get("message") or last.get("reason") if last.get("turnId") == turn_id else None
            if error and turn["status"] == "failed":
                turn["error"] = {"message": str(error)}
        return inferred

    def finalize(self, known_terminal=()) -> list[dict]:
        """The ended turns, oldest first. ``known_terminal`` names turns already recorded as ended."""
        outputs, self._outputs = self._outputs, {}
        for key, accumulator in outputs.items():
            # Outputs that never completed keep what was replayed.
            display, record = finished_display(accumulator)
            native = self._native_items.get(key)
            if native is not None:
                apply_display(native, "visibleOutput", display, record)
                self.observe_native_item(native, fallback_turn_id=native.get("turnId"))
        inferred = self._infer_terminals(set(known_terminal))
        completed_turns: list[dict] = []
        for turn_id in self._turn_order:
            turn = self._turns[turn_id]
            if turn_id in inferred and turn["status"] is None:
                # Recorded as ended here: contribute missing items, never a status.
                finalized = copy.deepcopy(turn)
                finalized.pop("status")
                completed_turns.append(finalized)
                continue
            if turn["status"] not in {"completed", "failed", "interrupted"}:
                continue
            has_response = any(item.get("type") != "userMessage" for item in turn["items"])
            if not has_response:
                continue
            finalized = copy.deepcopy(turn)
            for item in finalized["items"]:
                if item.get("status") == "inProgress":
                    if finalized["status"] == "completed" and item.get("nativeKind") == "workflow":
                        continue
                    item["status"] = "completed" if finalized["status"] == "completed" else finalized["status"]
            completed_turns.append(finalized)
        return completed_turns


class MuseConnection(ACPConnection):
    label = "Muse Code"

    def __init__(self, store, callback, options, *, command=None):
        if command is None:
            command = [resolve_runtime(store), "serve"]
            if options.get("yolo"):
                command.append("--disable-sandbox")
        removed = {"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AGENT_COORD_DELEGATION_ID", "AGENT_COORD_ZELLIJ_WAKE"}
        env = {k: v for k, v in os.environ.items() if k not in removed and not k.startswith("ZELLIJ")}
        env = client_environment(env, store.database_path, "muse", session_id=options.get("threadId"))
        # Starting a conversation should not trigger a shared runtime update.
        env["MUSE_NO_AUTO_UPDATE"] = "1"
        projection = getattr(store, "provider_projection", None) if store is not None else None
        self.configuration = None
        self.persistent_config = None
        self.notifications = None
        self.dispatcher = None

        if options.get("threadId"):
            if projection is not None:
                # Copy the overlay outside TemporaryDirectory so coordinator exit
                # during handover does not delete the surviving host's XDG_CONFIG_HOME.
                config_root = store.database_path.parent / "providers/muse/host-configs"
                config_root.mkdir(parents=True, exist_ok=True, mode=0o700)
                target_dir = config_root / f"{options['threadId']}-{uuid.uuid4().hex[:8]}"
                with host_config(store, options["threadId"]) as temp_config:
                    shutil.copytree(temp_config, target_dir, symlinks=True)
                self.persistent_config = target_dir
                env["XDG_CONFIG_HOME"] = str(target_dir)
            else:
                self.configuration = host_config(store, options["threadId"])
                env["XDG_CONFIG_HOME"] = self.configuration.name

        if projection is not None:
            try:
                super().__init__(
                    callback,
                    command=command,
                    cwd=options["cwd"],
                    env=env,
                    store=store,
                    provider="muse",
                    thread_id=options.get("threadId"),
                )
            except Exception:
                if self.persistent_config is not None:
                    shutil.rmtree(self.persistent_config, ignore_errors=True)
                raise
            return

        notifications: queue.Queue = queue.Queue()
        self.notifications = notifications

        def dispatch():
            while True:
                message = notifications.get()
                if message is None:
                    return
                try:
                    callback(message)
                except Exception as exc:
                    self.errors.append(str(exc)[-1000:])
                    callback({"method": "disconnected", "params": {"error": f"Invalid Muse event: {exc}"}})
                    return

        # Start dispatcher BEFORE opening pipes so early frames never queue to an unstarted consumer.
        self.dispatcher = threading.Thread(target=dispatch, daemon=True)
        self.dispatcher.start()
        try:
            super().__init__(notifications.put, command=command, cwd=options["cwd"], env=env)
        except Exception:
            notifications.put(None)
            self.dispatcher.join(timeout=3)
            if self.configuration:
                self.configuration.cleanup()
            raise

    def _init_attached(self, *, config_dir=None, **kwargs):
        self.configuration = None
        self.persistent_config = Path(config_dir) if config_dir else None
        self.notifications = None
        self.dispatcher = None

    def initialize(self):
        result = self.request("initialize", {"clientInfo": {"name": "ribbon_field", "version": "0.1.0"},
            "capabilities": {"userInputDialogs": True, "experimentalApi": True}})
        schema = result.get("schema", {})
        if not isinstance(schema, dict) or schema.get("version") != 1:
            raise CoordinationError("Unsupported Muse protocol schema version. Ribbon Field supports schema version 1; "
                                    "update Ribbon Field or select a compatible executable with AGENT_COORD_MUSE_BIN.")
        if result.get("sessionDurability", "durable") != "durable":
            raise CoordinationError("Muse must retain session history to support Ribbon Field conversations.")
        # MSP evolves additively. A fingerprint identifies a schema, not an
        # incompatibility; keep it diagnostic so routine host upgrades work.
        if schema.get("fingerprint") != SCHEMA_FINGERPRINT:
            logging.getLogger(__name__).warning(
                "Muse schema fingerprint differs from the Muse Code %s reference: expected %s, received %s. "
                "Continuing with schema version 1.", TESTED_VERSION, SCHEMA_FINGERPRINT, schema.get("fingerprint"))
        self.write({"method": "initialized"})
        return result

    def close(self):
        if self.closed:
            return
        handover = transport_handover_active(self.store)
        super().close()
        if self.notifications is not None:
            self.notifications.put(None)
        if self.dispatcher and self.dispatcher is not threading.current_thread():
            self.dispatcher.join(timeout=3)
        if self.configuration and not handover:
            self.configuration.cleanup()
        if self.persistent_config is not None and not handover:
            shutil.rmtree(self.persistent_config, ignore_errors=True)



def settings_developer_prompt() -> str:
    """The user's Muse ``run.developer_prompt`` setting, which a session prompt replaces."""
    path = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser() / "muse/settings.json"
    try:
        settings = json.loads(path.read_text()) if path.is_file() else {}
    except (OSError, ValueError):
        return ""
    run = settings.get("run") if isinstance(settings, dict) else None
    value = run.get("developer_prompt") if isinstance(run, dict) else settings.get("run.developer_prompt") if isinstance(settings, dict) else None
    return value.strip() if isinstance(value, str) else ""


def developer_prompt(store, thread_id, binding) -> str:
    """Settings developer text, then the coordination prefix and the thread's instructions."""
    composed = instruction_bindings.compose(store, thread_id, binding)
    configured = settings_developer_prompt()
    return configured + "\n\n" + composed if configured else composed

class MuseRPC:
    def __init__(self, store, on_event, *, connection_factory=MuseConnection):
        self.store, self.on_event, self.connection_factory = store, on_event, connection_factory
        self.connections, self.options, self.native, self.generations = {}, {}, {}, {}
        self.turns, self.completed, self.items, self.requests, self.settings = {}, {}, {}, {}, {}
        # thread_id -> {item_id: turn_id}: the turn whose item an item/delta extends.
        self.item_owners = {}
        # (thread_id, turn_id, item_id) -> (accumulator, turn_id) for streaming tool output.
        self.output_accumulators = {}
        self.due_output_writers = []
        # (thread_id, turn_id, item_id) -> monotonic time the streamed display was last published.
        self.output_published = {}
        # Orders the displays of streamed outputs, so a delayed refresh never replaces a newer one.
        self.last_output_sequence = 0
        self.seen = {}
        self.ready, self.terminal_turns, self.background_turns = set(), {}, {}
        self.request_history, self.answered, self.settled = {}, set(), set()
        self.active_request_ids = {}
        self.turn_events = {}
        self._replay_collectors = {}
        # Conversations whose turn a backend update is stopping, and that turn's
        # identity; late requests of that turn are not shown.
        self.update_stopping = set()
        self.update_stopped_turns = {}
        self.lock, self.catalog_lock = threading.RLock(), threading.Lock()
        self.permission_catalogs = {}
        # Serializes host start and session resume per conversation (prewarm,
        # turn/start, compaction), so a turn reuses a host a prewarm started.
        self.connection_locks = {}
        # Options of the last browser resume; prewarm starts the host with them.
        self.resume_options = {}
        # Native /compact capability saved with an established session: True, False
        # (the host lacks session/compact) or None (unknown). Loaded lazily per thread.
        self.compaction_support = {}
        # thread_id -> pending native compaction: {"token", "automatic"}.
        self.compactions = {}
        # Called as (thread_id, outcome) when a requested compaction settles.
        self.compaction_settled = None
        # Latest context occupancy per thread, and automatic compaction state:
        # attempted (until the next ordinary turn starts), before (occupancy when it
        # started), floor (an ineffective or failed attempt; wait for growth past it).
        self.context_used = {}
        self.auto_compaction = {}
        self.closed = False
        with store._connection() as db:
            self.initial_prompt = NativePromptState(store, "muse", db)
            db.execute("CREATE TABLE IF NOT EXISTS muse_sessions (thread_id TEXT PRIMARY KEY, native_id TEXT NOT NULL, cwd TEXT NOT NULL)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(muse_sessions)")}
            for column in (
                "channel",
                "native_session_id",
                "turn_id",
                "request_id",
                "options_json",
                "pending_approvals_json",
                "background_turns_json",
            ):
                if column not in columns:
                    db.execute(f"ALTER TABLE muse_sessions ADD COLUMN {column} TEXT")
        self.usage = MuseUsage(store, on_event)

    def _emit(self, method, thread_id, **params):
        self.on_event({"method": method, "params": {"threadId": thread_id, **params}})

    def _persist_session_state(self, thread_id: str) -> None:
        compaction = self.supports_compaction(thread_id)
        with self.lock:
            if isinstance(compaction, bool):
                self.compaction_support[thread_id] = compaction
            native_id = self.native.get(thread_id)
            options = dict(self.options.get(thread_id) or {})
            cwd = options.get("cwd")
            if not native_id or not cwd:
                return
            connection = self.connections.get(thread_id)
            channel = getattr(connection, "channel", None)
            config_dir = getattr(connection, "persistent_config", None)
            turn = self.turns.get(thread_id)
            turn_id = turn["id"] if turn else None
            request_id = self.active_request_ids.get(thread_id) if turn_id else None
            options_payload = {
                **options,
                "_settings": list(self.settings.get(thread_id, (options.get("model"), options.get("effort")))),
                "_config_dir": str(config_dir) if config_dir else None,
                "_items": copy.deepcopy(self.items.get(thread_id) or {}),
                "_supports_compaction": compaction,
            }
            approvals_payload = {
                "requests": {
                    key: copy.deepcopy(value)
                    for key, value in self.requests.items()
                    if value["thread"] == thread_id
                },
                "history": {
                    native_req_id: copy.deepcopy(req_params)
                    for (tid, native_req_id), req_params in self.request_history.items()
                    if tid == thread_id
                },
                "settled": [native_req_id for tid, native_req_id in self.settled if tid == thread_id],
                "answered": [
                    [native_req_id, stage_index]
                    for tid, native_req_id, stage_index in self.answered
                    if tid == thread_id
                ],
            }
            background_payload = copy.deepcopy(self.background_turns.get(thread_id) or {})
        options_json = json.dumps(options_payload, sort_keys=True)
        approvals_json = json.dumps(approvals_payload, sort_keys=True)
        background_json = json.dumps(background_payload, sort_keys=True)

        def write_row():
            with self.store.database_operation("muse.session_state"), self.store._connection() as db:
                db.execute(
                    """INSERT INTO muse_sessions (
                        thread_id, native_id, cwd, channel, native_session_id,
                        turn_id, request_id, options_json, pending_approvals_json, background_turns_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        native_id = excluded.native_id,
                        cwd = excluded.cwd,
                        channel = excluded.channel,
                        native_session_id = excluded.native_session_id,
                        turn_id = excluded.turn_id,
                        request_id = excluded.request_id,
                        options_json = excluded.options_json,
                        pending_approvals_json = excluded.pending_approvals_json,
                        background_turns_json = excluded.background_turns_json""",
                    (
                        thread_id,
                        native_id,
                        cwd,
                        channel,
                        native_id,
                        turn_id,
                        request_id,
                        options_json,
                        approvals_json,
                        background_json,
                    ),
                )

        run_or_capture_write(write_row, required=True)

    @staticmethod
    def _approval_display(thread_id: str, turn_id: str | None, pending: dict) -> tuple[str, dict]:
        params = pending["request"]
        question = pending["question"]
        choices = pending["choices"]
        display: dict = {"threadId": thread_id, "turnId": turn_id}
        if question:
            display.update(
                allowCancel=True,
                questions=[
                    {
                        **q,
                        "allowCustomAnswer": q.get("selection", {}).get("mode") != "multiple",
                        "multiSelect": q.get("selection", {}).get("mode") == "multiple",
                    }
                    for q in params["questions"]
                ],
            )
            return "item/tool/requestUserInput", display
        reason = params.get("toolName", "Muse tool request")
        args = params.get("rawArgs", {})
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        if isinstance(args, dict) and args.get("sandbox_permissions") == "require_escalated":
            reason = "Run outside the workspace sandbox"
            justification = args.get("justification")
            if isinstance(justification, str) and justification.strip():
                reason += ": " + justification.strip()
        display.update(
            reason=reason,
            command=params.get("subject", {}).get("command") or params.get("rawArgs", ""),
            availableDecisions=list(choices) + ([] if "cancel" in choices else ["cancel"]),
        )
        return "item/commandExecution/requestApproval", display

    def attach_channel(self, thread_id, channel, pid, *, returncode=None):
        """Rebind a surviving Muse MSP channel during CoordinatorProjection.load()."""
        projection = getattr(self.store, "provider_projection", None)
        if not thread_id:
            attached = self.connection_factory.attach(
                self.store, lambda _: None, None, channel, pid, provider="muse", returncode=returncode
            )
            if returncode is None and projection is not None:
                projection.close_channel(channel)
            return attached

        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT * FROM muse_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
            prompt_row = None
            if row is not None:
                native_id = row["native_session_id"] or row["native_id"]
                prompt_row = db.execute(
                    "SELECT started FROM native_prompt_initialization WHERE provider='muse' AND thread_id=? AND native_id=?",
                    (thread_id, native_id),
                ).fetchone()
        if row is None:
            attached = self.connection_factory.attach(
                self.store, lambda _: None, thread_id, channel, pid, provider="muse", returncode=returncode
            )
            if returncode is None and projection is not None:
                projection.close_channel(channel)
            return attached

        native_id = row["native_session_id"] or row["native_id"]
        cwd = row["cwd"]
        saved_options = json.loads(row["options_json"]) if row["options_json"] else {"cwd": cwd, "permission_mode": ":ask-me", "yolo": False}
        saved_settings = tuple(saved_options.pop("_settings", [saved_options.get("model"), saved_options.get("effort")]))
        config_dir = saved_options.pop("_config_dir", None)
        saved_items = saved_options.pop("_items", {})
        saved_compaction = saved_options.pop("_supports_compaction", None)
        active_turn_id = row["turn_id"]
        active_request_id = row["request_id"]
        raw_approvals = json.loads(row["pending_approvals_json"]) if row["pending_approvals_json"] else {}
        if "requests" in raw_approvals or "history" in raw_approvals:
            approvals = raw_approvals.get("requests") or {}
            req_history = raw_approvals.get("history") or {}
            settled_ids = raw_approvals.get("settled") or []
            answered_entries = raw_approvals.get("answered") or []
        else:
            approvals = raw_approvals
            req_history, settled_ids, answered_entries = {}, [], []
        background = json.loads(row["background_turns_json"]) if row["background_turns_json"] else {}
        saved_history = read_history(self.store, thread_id) or {"id": thread_id, "turns": []}

        generation = object()
        connection = self.connection_factory.attach(
            self.store,
            lambda message, tid=thread_id, gen=generation: self._message(tid, gen, message),
            thread_id,
            channel,
            pid,
            provider="muse",
            returncode=returncode,
            config_dir=config_dir,
        )

        with self.lock:
            self.generations[thread_id] = generation
            self.connections[thread_id] = connection
            self.native[thread_id] = native_id
            self.options[thread_id] = dict(saved_options)
            self.settings[thread_id] = saved_settings
            self.seen[thread_id] = set()
            self.items[thread_id] = scoped_items(saved_items)
            if isinstance(saved_compaction, bool):
                self.compaction_support[thread_id] = saved_compaction
            self.item_owners[thread_id] = {native["itemId"]: native["turnId"]
                                           for native in self.items[thread_id].values()
                                           if isinstance(native, dict) and native.get("itemId") and native.get("turnId")}
            self.terminal_turns[thread_id] = {
                t["id"] for t in saved_history.get("turns", []) if t.get("status") != "inProgress"
            }
            self.ready.add(thread_id)
            if prompt_row is not None and not prompt_row[0]:
                self.initial_prompt.pending[thread_id] = native_id
            else:
                self.initial_prompt.pending.pop(thread_id, None)

            # Restore background workflow turns from persisted state and history.
            for hist_turn in saved_history.get("turns", []):
                if hist_turn.get("status") == "completed" and any(
                    item.get("nativeKind") == "workflow" and item.get("status") == "inProgress"
                    for item in hist_turn.get("items", [])
                ):
                    background.setdefault(hist_turn["id"], copy.deepcopy(hist_turn))
            if background:
                self.background_turns[thread_id] = background

            if active_turn_id:
                existing_turn = next(
                    (
                        copy.deepcopy(t)
                        for t in saved_history.get("turns", [])
                        if t.get("id") == active_turn_id
                    ),
                    None,
                )
                if existing_turn is None:
                    existing_turn = {"id": active_turn_id, "status": "inProgress", "items": []}
                else:
                    existing_turn["status"] = "inProgress"
                self.turns[thread_id] = existing_turn
                self.turn_events[active_turn_id] = threading.Event()
                if active_request_id:
                    self.active_request_ids[thread_id] = active_request_id
                    connection.bind_pending_request(
                        active_request_id,
                        on_response=lambda outcome, tid=thread_id, t_id=active_turn_id: self._rebound_turn_start_done(tid, t_id, outcome),
                    )

            for native_req_id, req_params in req_history.items():
                self.request_history[(thread_id, native_req_id)] = req_params
            for native_req_id in settled_ids:
                self.settled.add((thread_id, native_req_id))
            for native_req_id, stage_index in answered_entries:
                self.answered.add((thread_id, native_req_id, stage_index))
            for key, entry in approvals.items():
                self.requests[key] = entry
                self.request_history.setdefault((thread_id, entry["native_id"]), copy.deepcopy(entry["request"]))

        sessions = getattr(projection, "sessions", None) if projection is not None else None
        if sessions is not None:
            with sessions.lock:
                sessions.loaded.add(thread_id)
                sessions.loaded_clients[thread_id] = "muse"
                if active_turn_id:
                    sessions.active[thread_id] = active_turn_id
                existing_ids = {r.get("id") for r in sessions.requests.values()}
                for key, entry in approvals.items():
                    if key not in existing_ids:
                        method, params = self._approval_display(thread_id, entry.get("turn") or active_turn_id, entry)
                        ui_key = str(uuid.uuid4())
                        sessions.requests[ui_key] = {
                            "id": key,
                            "method": method,
                            "params": params,
                            "key": ui_key,
                            "received_at": self.store.clock(),
                        }
                # Reattached requests bypass capture; open their turn wait.
                execution = getattr(sessions, "execution", None)
                if execution is not None:
                    execution.open_restored_waits(thread_id)
        return connection

    def _rebound_turn_start_done(self, thread_id: str, turn_id: str, future) -> None:
        with self.lock:
            if self.turns.get(thread_id, {}).get("id") != turn_id:
                return
            self.active_request_ids.pop(thread_id, None)
        try:
            result = future.result()
            if result.get("turnId") != turn_id or result.get("disposition") not in {"started", "queued"}:
                raise CoordinationError("Muse did not start the expected turn. Review the native session before retrying.")
            run_or_capture_write(lambda: self.initial_prompt.confirm(thread_id), required=True)
            self._persist_session_state(thread_id)
        except Exception as exc:
            self._shutdown(thread_id)
            self._finish(thread_id, "failed", str(exc))

    def _history(self, thread_id, *, include_turns=True):
        if not include_turns:
            with self.lock:
                # A pending compaction occupies the native run like a turn.
                busy = thread_id in self.turns or thread_id in self.compactions
                return {"id": thread_id, "turns": [], "status": {"type": "active" if busy else "idle"}}
        history = read_history(self.store, thread_id)
        if history is None:
            history = {"id": thread_id, "turns": []}
        return self.reconcile_history(thread_id, history)

    def reconcile_history(self, thread_id, history):
        """Reconcile a caller-owned mirror without reading persisted history."""
        with self.lock:
            self._render_outputs_locked(thread_id)
            active = self.turns.get(thread_id)
            updates = dict(self.background_turns.get(thread_id, {}))
            for latest in (self.completed.get(thread_id), active):
                if latest:
                    updates[latest["id"]] = latest
            turns = history.setdefault("turns", [])
            for identity, latest in updates.items():
                index = next((i for i, turn in enumerate(turns) if turn["id"] == identity), None)
                if index is None:
                    turns.append(copy.deepcopy(latest))
                elif (latest is active or identity in self.background_turns.get(thread_id, {})
                      or turns[index].get("status") not in {"completed", "failed", "interrupted"}):
                    turns[index].update(copy.deepcopy(latest))
            if not active:
                for turn in history.get("turns", []):
                    if turn.get("status") == "inProgress":
                        turn["status"] = "interrupted"
            # A pending compaction occupies the native run like a turn.
            history["status"] = {"type": "active" if active or thread_id in self.compactions else "idle"}
            return history

    @staticmethod
    def _options(params):
        mode = params.get("permissionMode") or legacy_mode("muse", params.get("approvalPolicy") == "never")
        return {"cwd": params["cwd"], "model": params.get("model"),
                "effort": params.get("effort") or params.get("config", {}).get("model_reasoning_effort"),
                "permission_mode": mode, "yolo": mode == ":unrestricted"}

    def permission_modes(self, cwd):
        # The native catalog carries managed availability and custom profiles.
        # A host cannot negotiate its shell sandbox after startup. The four
        # native built-ins have a known launch posture; unknown profiles cannot
        # be offered faithfully until the protocol also exposes their axes.
        with self.catalog_lock:
            if cwd in self.permission_catalogs:
                return copy.deepcopy(self.permission_catalogs[cwd])
            probe = self.connection_factory(self.store, lambda message: None, {"cwd": cwd})
            try:
                probe.initialize()
                result = probe.request("permissionProfile/list", {})
                catalog = []
                for entry in result.get("profiles", []):
                    native_id = entry.get("profileId")
                    if not isinstance(native_id, str) or not native_id:
                        continue
                    known = native_id in {":read-only", ":ask-me", ":auto-review", ":unrestricted"}
                    available = entry.get("available") is True and known
                    reason = ("This runtime does not expose the custom profile's shell sandbox requirements."
                              if not known else ", ".join(entry.get("unavailableReasons", [])))
                    catalog.append({"id": native_id, "label": entry.get("label") or native_id,
                                    "description": entry.get("description") or "", "available": available,
                                    **({"reason": reason or "The native runtime excludes this profile."} if not available else {})})
                if not catalog:
                    raise CoordinationError("Muse did not advertise permission profiles. Update Muse Code.")
                self.permission_catalogs[cwd] = catalog
                return copy.deepcopy(catalog)
            finally:
                probe.close()

    def permission_state(self, thread_id):
        return self.options.get(thread_id, {}).get("permission_mode") if thread_id in self.connections else None

    @staticmethod
    def _command(connection, method, *, timeout=60, **params):
        kwargs = {"timeout": timeout} if accepts_keyword(connection.request, "timeout") else {}
        return connection.request(method, {"commandId": command_id(), **params}, **kwargs)

    @staticmethod
    def _input(parts):
        inputs = []
        for part in parts:
            if part["type"] == "text":
                inputs.append({"type": "text", "text": part["text"]})
            elif part["type"] == "image":
                header, data = part["url"].split(",", 1)
                inputs.append({"type": "image", "mediaType": header[5:].split(";")[0], "base64Data": data})
        return inputs

    def _connection_lock(self, thread_id):
        with self.lock:
            return self.connection_locks.setdefault(thread_id, threading.RLock())

    def _options_match(self, thread_id, options):
        """A request without a model keeps the host's resolved default model."""
        current = self.options.get(thread_id)
        if current is None:
            return False
        if options.get("model") is None:
            current = {**current, "model": None}
        return current == options

    def prewarm(self, thread_id):
        """Start the MSP host and resume the native session before the next message.

        Entering the composer signals a message; the turn then need not wait for
        the host, its handshake and session/resume. The connection lock makes a
        turn that starts meanwhile wait for this start and reuse it. Sessions
        without a first turn are not started: Muse reclaims them.
        """
        with self._connection_lock(thread_id):
            with self.lock:
                options = self.resume_options.get(thread_id) or self.options.get(thread_id)
                if (self.closed or options is None or thread_id in self.turns or thread_id in self.update_stopping
                        or thread_id in self.compactions):
                    return False
                options = dict(options)
            current = self.connections.get(thread_id)
            if current is not None and current.process.poll() is None and self._options_match(thread_id, options):
                return False
            with self.store.reading(), self.store._connection() as db:
                saved = db.execute("SELECT 1 FROM muse_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
            if saved is None:
                return False
            self._connection(thread_id, options)
            return True

    def _connection(self, thread_id, options):
        with self._connection_lock(thread_id):
            with self.lock:
                self.resume_options[thread_id] = dict(options)
            return self._open_connection(thread_id, options)

    def _open_connection(self, thread_id, options):
        current = self.connections.get(thread_id)
        if current and (current.process.poll() is not None or not self._options_match(thread_id, options)):
            self._shutdown(thread_id)
            current = None
        if current:
            return current
        with self.store._connection() as db:
            row = db.execute("SELECT native_id, native_session_id, cwd FROM muse_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
        if row and row["cwd"] != options["cwd"]:
            raise CoordinationError("Muse sessions keep their original workspace. Start a new session in the new directory.")
        saved_native = (row["native_session_id"] or row["native_id"]) if row else None
        generation = object()
        self.generations[thread_id] = generation
        connection = self.connection_factory(self.store,
            lambda message: self._message(thread_id, generation, message), {**options, "threadId": thread_id})
        self.connections[thread_id] = connection
        self.native[thread_id] = saved_native if saved_native else thread_id
        self.seen[thread_id] = set()
        self.items[thread_id] = {}
        self.item_owners[thread_id] = {}
        history = read_history(self.store, thread_id) or {}
        saved_turns = history.get("turns", [])
        self.terminal_turns[thread_id] = {t["id"] for t in saved_turns
                                          if t.get("status") != "inProgress"}
        profile = options["permission_mode"]
        binding = instruction_bindings.load(self.store, thread_id)
        # Bound threads send one nonblank developer prompt on every start and
        # resume; Muse keeps settings text otherwise, so unbound threads omit it.
        session_config = ({"config": {"developerPrompt": developer_prompt(self.store, thread_id, binding)}}
                          if binding is not None else {})
        try:
            initialized = connection.initialize()
            server = (initialized or {}).get("serverInfo") if isinstance(initialized, dict) else None
            if isinstance(server, dict) and supports_native_compaction(server.get("version")):
                connection.supports_compaction = True
            collector = None
            if saved_native:
                collector = _MuseReplayCollector(thread_id, self._item, self.store.transcripts)
                self._replay_collectors[thread_id] = collector
                try:
                    result = self._command(connection, "session/resume", sessionId=saved_native,
                                           excludeItems=False, permissionProfile=profile, **session_config)
                finally:
                    self._replay_collectors.pop(thread_id, None)
                if result["session"].get("activeTurnId"):
                    raise CoordinationError("Muse reports an existing active turn. Stop it in Muse before resuming here.")
                collector.observe_resume_result(result)
                session_meta = result.get("session") or {}
                history_meta = result.get("history") or {}
                # ``none`` serves no history; an unknown mode is paged too (MSP: a
                # client treats an unknown mode as "page it yourself").
                if (
                    history_meta.get("mode") not in FOLDED_HISTORY_MODES
                    and isinstance(session_meta.get("turnCount"), int)
                    and session_meta["turnCount"] > len(saved_turns)
                ):
                    cursor = None
                    for _ in range(32):
                        page_params = {"sessionId": saved_native, "direction": "forward", "limit": 200}
                        if cursor:
                            page_params["cursor"] = cursor
                        page = connection.request("view/page", page_params)
                        for event in page.get("events") or []:
                            collector.observe_event(event)
                        cursor = page.get("nextCursor")
                        if not cursor:
                            break
            else:
                params = {"sessionId": thread_id, "workspaceRoot": options["cwd"],
                          "workspaceRoots": list(dict.fromkeys([options["cwd"], str(self.store.database_path.parent)])),
                          "permissionProfile": profile}
                if options.get("model"):
                    params["modelId"] = options["model"]
                params.update(session_config)
                result = self._command(connection, "session/start", **params)
            session = result["session"]
            native_id = session["sessionId"]
            if native_id != self.native[thread_id]:
                raise CoordinationError("Muse returned a different session identity; refusing to replace the conversation.")
            self.usage.snapshot(thread_id, native_id, result)
            # Preserve the native identity even when a subsequent setting fails.
            with self.store._connection() as db:
                db.execute(
                    """INSERT INTO muse_sessions (thread_id, native_id, cwd, channel, native_session_id)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        native_id = excluded.native_id,
                        cwd = excluded.cwd,
                        channel = excluded.channel,
                        native_session_id = excluded.native_session_id""",
                    (thread_id, native_id, options["cwd"], getattr(connection, "channel", None), native_id),
                )
                self.initial_prompt.bind(db, thread_id, native_id, resumed=saved_native is not None)
            # Approval mode alone does not change the filesystem/network policy.
            # Prove the native profile was committed before admitting any turn.
            state = session.get("permissionState") or {}
            if not state.get("profileId"):
                read_result = self._command(connection, "session/read", sessionId=native_id)
                if collector is not None:
                    collector.observe_resume_result(read_result)
                snapshot = read_result["session"]
                state = snapshot.get("permissionState") or {}
            if state.get("profileId") != profile:
                raise CoordinationError(f"Muse did not apply the requested {profile} permission profile; no turn was started.")
            if collector is not None:
                replayed_turns = collector.finalize(self.terminal_turns[thread_id])
                if replayed_turns:
                    self.terminal_turns[thread_id].update(t["id"] for t in replayed_turns)
                    if reconcile_replayed_history(self.store, self.on_event, thread_id, replayed_turns):
                        self.initial_prompt.confirm(thread_id)
            if saved_native:
                if options.get("model") and options["model"] != session.get("modelId"):
                    self._command(connection, "session/setModel", sessionId=native_id, model={"modelId": options["model"]})
            if options.get("effort"):
                self._command(connection, "session/setReasoningEffort", sessionId=native_id, reasoningEffort=options["effort"])
            self.settings[thread_id] = (options.get("model") or session.get("modelId"), options.get("effort"))
            self.options[thread_id] = {**options, "model": self.settings[thread_id][0]}
            self.terminal_turns[thread_id].update(t["turnId"] for t in session.get("turns", [])
                if t.get("terminal") and t.get("turnId"))
            self.ready.add(thread_id)
            self._persist_session_state(thread_id)
            return connection
        except Exception:
            self._shutdown(thread_id)
            raise

    def _models(self):
        # Refresh instead of retaining an unauthenticated/old subscription catalog.
        with self.catalog_lock:
            root = self.store.database_path.parent / "providers/muse"
            root.mkdir(parents=True, exist_ok=True)
            probe = self.connection_factory(self.store, lambda message: None, {"cwd": str(root)})
            try:
                probe.initialize()
                entries = probe.request("model/list", {}).get("models", [])
                catalog = []
                for entry in entries:
                    descriptions = {v["tier"]: v.get("description", "") for v in entry.get("reasoningEffortVariants", [])}
                    variants = entry.get("variants")
                    if not isinstance(variants, list):
                        variants = list(descriptions)
                    catalog.append({"id": entry["modelId"], "model": entry["modelId"],
                        "displayName": entry.get("displayLabel", entry["modelId"]),
                        "description": entry.get("description") or "", "isDefault": entry.get("isDefault", False),
                        "defaultReasoningEffort": entry.get("defaultReasoningEffort"),
                        "supportedReasoningEfforts": [{"reasoningEffort": v, "description": descriptions.get(v, "")}
                                                       for v in variants]})
                if not catalog:
                    raise CoordinationError("Muse did not advertise any models. Run muse login, verify your model access, then try again.")
                return catalog
            finally:
                probe.close()

    def supports_compaction(self, thread_id):
        """Whether native /compact is available, before or without a live host.

        A live host's observation wins. Otherwise the capability saved with the
        established session, then the installed runtime's version: Muse Code
        1.4.28 serves session/compact. A session without a first turn is unknown.
        """
        observed = getattr(self.connections.get(thread_id), "supports_compaction", None)
        if isinstance(observed, bool):
            return observed
        with self.lock:
            if thread_id in self.compaction_support:
                return self.compaction_support[thread_id]
        if not thread_id:
            return None
        try:
            with self.store.reading(), self.store._connection() as db:
                row = db.execute("SELECT options_json FROM muse_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
        except Exception:  # noqa: BLE001 -- a capability probe never fails a read.
            return None
        if row is None:
            return None  # Not established; decided when the session is saved.
        try:
            saved = (json.loads(row["options_json"]) if row["options_json"] else {}).get("_supports_compaction")
        except (TypeError, ValueError, AttributeError):
            saved = None
        if not isinstance(saved, bool):
            saved = True if supports_native_compaction(installed_version(self.store)) else None
        with self.lock:
            return self.compaction_support.setdefault(thread_id, saved)

    def compacting(self, thread_id):
        with self.lock:
            return thread_id in self.compactions

    def _context_used(self, thread_id):
        with self.lock:
            used = self.context_used.get(thread_id)
        if used is None:
            # After a restart, the last occupancy Muse reported for this thread.
            try:
                context = (self.store.usage.summary(thread_id) or {}).get("context") or {}
                used = context.get("used_tokens")
            except Exception:  # noqa: BLE001
                used = None
            if isinstance(used, int):
                with self.lock:
                    used = self.context_used.setdefault(thread_id, used)
        return used if isinstance(used, int) else None

    def auto_compaction_due(self, thread_id):
        """Whether the idle thread's observed context warrants automatic compaction.

        One attempt per ordinary turn. An attempt that failed, or left the context
        above the threshold, waits until the context grows by another quarter of the
        threshold, so compaction never repeats back to back.
        """
        threshold = auto_compact_threshold()
        if not threshold or self.closed:
            return False
        used = self._context_used(thread_id)
        with self.lock:
            state = self.auto_compaction.get(thread_id, {})
            if (used is None or used < threshold or state.get("attempted") or thread_id in self.turns
                    or thread_id in self.compactions or thread_id in self.update_stopping):
                return False
            floor = state.get("floor")
            if floor is not None and used < floor + max(1, threshold // 4):
                return False
        if self.background_active(thread_id) or self.pending_requests(thread_id):
            return False  # Native background work owns the run; compaction waits for it.
        return self.supports_compaction(thread_id) is True

    def begin_auto_compaction(self, thread_id):
        used = self._context_used(thread_id)
        with self.lock:
            previous = self.auto_compaction.get(thread_id, {})
            self.auto_compaction[thread_id] = {"attempted": True, "before": used, "floor": previous.get("floor")}

    def auto_compaction_failed(self, thread_id):
        """A rejected start: retry only after the context grows further."""
        with self.lock:
            state = self.auto_compaction.setdefault(thread_id, {"attempted": True})
            state["floor"] = state.get("before") or self.context_used.get(thread_id) or 0

    def _settle_compaction(self, thread_id, outcome, *, token=None, after=None):
        """End a requested compaction: record its result and release held input."""
        threshold = auto_compact_threshold()
        with self.lock:
            pending = self.compactions.get(thread_id)
            if pending is None or (token is not None and pending["token"] is not token):
                return
            self.compactions.pop(thread_id)
            timer = pending.get("timer")
            if isinstance(after, int):
                self.context_used[thread_id] = after
            state = self.auto_compaction.get(thread_id)
            if pending["automatic"] and state is not None:
                if outcome == "compacted":
                    used = after if isinstance(after, int) else self.context_used.get(thread_id)
                    state["floor"] = used if threshold and isinstance(used, int) and used >= threshold else None
                else:
                    state["floor"] = state.get("before") or self.context_used.get(thread_id) or 0
            callback = self.compaction_settled
        if timer is not None:
            timer.cancel()
        if callback is not None:
            try:
                callback(thread_id, outcome)
            except Exception:  # noqa: BLE001 -- the provider's state is already settled.
                logging.getLogger(__name__).exception("Could not release input held for Muse compaction")

    def request(self, method, params=None):
        if self.closed:
            raise CoordinationError("Muse connection is closed. Restart Ribbon Field.")
        params = params or {}
        thread_id = params.get("threadId")
        if method == "model/list":
            return {"data": self._models()}
        if method == "thread/start":
            thread_id = command_id()
            # Native startup housekeeping reclaims sessions without a first
            # turn. Reserve the app identity now; open Muse only when sending.
            options = self._options(params)
            return {"thread": self._history(thread_id), "model": options["model"],
                    "reasoningEffort": options["effort"]}
        if method == "thread/resume" and params.get("cwd"):
            with self.lock:
                self.resume_options[thread_id] = self._options(params)
        if method in {"thread/resume", "thread/read"}:
            include_turns = not params.get("excludeTurns", False) if method == "thread/resume" else params.get("includeTurns", True)
            return {"thread": self._history(thread_id, include_turns=include_turns)}
        if method in {"thread/archive", "thread/unarchive", "thread/name/set"}:
            if method == "thread/archive":
                self._shutdown(thread_id)
            return {}
        if method == "turn/steer":
            # Keep completion behind the acknowledgement and display update.
            # MuseConnection drains RPC responses independently of its events.
            with self.lock:
                turn = self.turns.get(thread_id)
                if not turn or turn["id"] != params.get("expectedTurnId"):
                    raise CoordinationError("The active Muse turn changed or finished. Your message was not sent.")
                connection = self.connections.get(thread_id)
                if not connection:
                    raise CoordinationError("Muse disconnected. Stop the turn and send again.")
                identity = command_id()
                result = connection.request("turn/steer", {"commandId": identity,
                    "sessionId": self.native[thread_id], "expectedTurnId": turn["id"],
                    "input": self._input(params["input"])})
                if (result.get("commandId") != identity or result.get("turnId") != turn["id"]
                        or result.get("status") != "accepted"):
                    raise CoordinationError("Muse did not confirm steering the expected turn. Review the native session before retrying.")
                user = {"id": str(uuid.uuid4()), "type": "userMessage", "content": application_context.authored_parts(params["input"])}
                turn["items"].append(user)
                self._emit("item/completed", thread_id, turnId=turn["id"], item=copy.deepcopy(user))
                return {"turnId": turn["id"]}
        if method == "thread/compact/start":
            if thread_id in self.turns:
                raise ProviderCommandRejected("Wait for the active turn to finish, or stop it before compacting.")
            if self.compacting(thread_id):
                raise ProviderCommandRejected("Muse is already compacting this conversation.")
            connection = self._connection(thread_id, self._options(params))
            identity = command_id()
            compact = {"commandId": identity, "sessionId": self.native[thread_id]}
            text = next((part.get("text", "") for part in params.get("input") or [] if part.get("type") == "text"), "")
            if text.strip().lower().startswith("/compact"):
                # Muse 1.4.28 (experimental surface): guidance for the summary.
                instructions = text.strip()[len("/compact"):].strip()
                if instructions:
                    compact["instructions"] = instructions
            token = object()
            with self.lock:
                if thread_id in self.turns or thread_id in self.compactions:
                    raise ProviderCommandRejected("Wait for the active turn to finish, or stop it before compacting.")
                # Registered before the request: the terminal item can precede the reply.
                self.compactions[thread_id] = {"token": token, "automatic": bool(params.get("automatic"))}
            try:
                result = connection.request("session/compact", compact)
            except BaseException as error:
                with self.lock:
                    if self.compactions.get(thread_id, {}).get("token") is token:
                        self.compactions.pop(thread_id)
                if isinstance(error, ACPError):
                    if error.code == -32601:
                        connection.supports_compaction = False
                        with self.lock:
                            self.compaction_support[thread_id] = False
                        self._persist_session_state(thread_id)
                        raise ProviderCommandRejected("This Muse host does not offer /compact.") from error
                    if "compaction_unavailable" in str(error):
                        # The selected model provider cannot summarize now; the host serves
                        # session/compact, so the saved capability is unchanged.
                        raise ProviderCommandRejected(
                            "Muse could not compact with the selected model provider.") from error
                    if error.code == -32030:
                        raise ProviderCommandRejected(str(error)) from error
                raise
            if result.get("commandId") != identity or result.get("status") not in {"accepted", "noop", "queued"}:
                self._settle_compaction(thread_id, "failed", token=token)
                raise CoordinationError("Muse did not confirm the compaction request. Check the conversation before retrying.")
            # MSP attaches the terminal item (including no-op) to the existing
            # native turn. No new prompt or artificial turn is created; the
            # compaction ends with its terminal compaction item.
            if result.get("status") == "noop":
                self._settle_compaction(thread_id, "noop", token=token)
                return {**result, "pending": False}
            timer = threading.Timer(COMPACTION_TIMEOUT_SECONDS, self._settle_compaction,
                                    args=(thread_id, "failed"), kwargs={"token": token})
            timer.daemon = True
            with self.lock:
                pending = self.compactions.get(thread_id)
                if pending is None or pending["token"] is not token:
                    return {**result, "pending": False}  # Its terminal item already arrived.
                pending["timer"] = timer
            timer.start()
            return {**result, "pending": True}
        if method == "turn/start":
            if thread_id in self.turns:
                raise CoordinationError("A Muse turn is already running.")
            if self.compacting(thread_id):
                raise ProviderCommandRejected("Muse is compacting this conversation. Your message was not sent; send it when compaction finishes.")
            self.update_stopping.discard(thread_id)
            self.update_stopped_turns.pop(thread_id, None)
            with self.lock:
                if thread_id in self.auto_compaction:
                    self.auto_compaction[thread_id]["attempted"] = False
            connection = self._connection(thread_id, self._options(params))
            inputs = self._input(params["input"])
            initial = thread_id in self.initial_prompt.pending
            changes = self.store.threads.observe_context(thread_id, initial=initial)
            if initial:
                # Explicit identity also works in native tools that sanitize their environment.
                command = shlex.join(["env", f"AGENT_COORD_SESSION_ID={thread_id}", f"AGENT_COORD_DB={self.store.database_path}", "agent-coord"])
                # A bound thread already carries the static prefix in its developer prompt.
                context = coordination_bootstrap(
                    self.store, thread_id, command=command,
                    include_thread_instructions=instruction_bindings.load(self.store, thread_id) is None)
                if not self.options[thread_id]["yolo"] and not self.store.database_path.resolve().is_relative_to(Path(params["cwd"]).resolve()):
                    context += "\n" + MUSE_ESCALATION_NOTE
                inputs.insert(0, {"type": "text", "text": context})
            elif changes:
                inputs.insert(0, {"type": "text", "text": "Updated coordination context: " + json.dumps(changes, sort_keys=True)})
            turn = {"id": command_id(), "status": "inProgress", "items": [
                {"id": str(uuid.uuid4()), "type": "userMessage", "content": application_context.authored_parts(params["input"])}]}
            request_id = str(uuid.uuid4())
            if not self._start_turn(thread_id, turn, request_id=request_id):
                raise CoordinationError("Muse started another turn. Your message was not sent; send it again to steer that turn.")
            try:
                turn_params = {
                    "commandId": turn["id"],
                    "sessionId": self.native[thread_id],
                    "input": inputs,
                    "displayText": "\n".join(p.get("text", "[Image]") for p in application_context.authored_parts(params["input"])),
                }
                if hasattr(connection, "submit") and accepts_keyword(connection.submit, "request_id"):
                    future = connection.submit("turn/start", turn_params, request_id=request_id)
                    try:
                        result = future.result(timeout=60)
                    finally:
                        with connection.lock:
                            connection.pending.pop(request_id, None)
                else:
                    result = connection.request("turn/start", turn_params)
                with self.lock:
                    self.active_request_ids.pop(thread_id, None)
                if result.get("turnId") != turn["id"] or result.get("disposition") not in {"started", "queued"}:
                    raise CoordinationError("Muse did not start the expected turn. Review the native session before retrying.")
                self.initial_prompt.confirm(thread_id)
                self._persist_session_state(thread_id)
            except Exception as exc:
                self._shutdown(thread_id)
                self._finish(thread_id, "failed", str(exc))
                raise
            model, effort = self.settings[thread_id]
            return {"turn": copy.deepcopy(turn), "model": model, "reasoningEffort": effort}
        if method == "turn/interrupt":
            with self.lock:
                turn = self.turns.get(thread_id)
                if not turn or turn["id"] != params["turnId"]:
                    raise CoordinationError("The active Muse turn changed or finished.")
                pending_approval = any(value["thread"] == thread_id and value.get("turn") in {None, turn["id"]}
                                       for value in self.requests.values())
                if params.get("runtimeUpdate"):
                    if pending_approval:
                        raise CoordinationError("Muse is waiting for an approval or answer; the update did not stop this turn.")
                    self.update_stopping.add(thread_id)
                    self.update_stopped_turns[thread_id] = turn["id"]
                turn_id = turn["id"]
                turn_event = self.turn_events.setdefault(turn_id, threading.Event())
                connection = self.connections.get(thread_id)
                native_id = self.native.get(thread_id)
            settled = False
            deadline = time.monotonic() + 2.0
            if connection is not None and native_id is not None:
                try:
                    self._command(connection, "turn/interrupt", timeout=2.0, sessionId=native_id, turnId=turn_id)
                except CoordinationError:
                    pass
                if isinstance(connection, ACPConnection) and not pending_approval:
                    settled = turn_event.wait(timeout=max(0.0, deadline - time.monotonic()))
            if not settled:
                self._finish(thread_id, "interrupted")
                self._shutdown(thread_id)
            return {}
        raise CoordinationError(f"Muse does not support {method}.")

    def _start_turn(self, thread_id, turn, *, request_id=None):
        with self.lock:
            if thread_id not in self.ready or thread_id in self.turns:
                return False
            if turn["id"] in self.terminal_turns.get(thread_id, set()):
                return False
            background = self.background_turns.get(thread_id, {})
            self.items[thread_id] = {key: item for key, item in self.items.get(thread_id, {}).items()
                                     if item.get("turnId") in background}
            self.item_owners[thread_id] = {item_id: owner for item_id, owner in self.item_owners.get(thread_id, {}).items()
                                           if owner in background}
            self.turns[thread_id] = turn
            self.turn_events[turn["id"]] = threading.Event()
            if request_id is not None:
                self.active_request_ids[thread_id] = request_id
        self._persist_session_state(thread_id)
        self._emit("turn/started", thread_id, turn=copy.deepcopy(turn))
        return True

    def background_active(self, thread_id=None):
        with self.lock:
            histories = (self.background_turns.values() if thread_id is None else
                         [self.background_turns.get(thread_id, {})])
            return any(item.get("nativeKind") == "workflow" and item.get("status") == "inProgress"
                       for turns in histories for turn in turns.values()
                       for item in turn["items"])

    def pending_requests(self, thread_id):
        with self.lock:
            return any(value["thread"] == thread_id for value in self.requests.values())

    def release(self, thread_id):
        if (thread_id in self.turns or self.compacting(thread_id) or self.background_active(thread_id)
                or self.pending_requests(thread_id)):
            return False
        self._shutdown(thread_id)
        return True

    def _retain_snapshot(self, thread_id, params):
        """Bound a native item snapshot's output outside the adapter lock.

        Returns the item to apply, or None for a stale revision. Output files
        are written here, so the adapter lock never waits on the disk.
        """
        native = copy.deepcopy(params["item"])
        if not isinstance(native, dict) or native.get("kind") == "userMessage" or not native.get("itemId"):
            return native
        item_id = native["itemId"]
        with self.lock:
            turn = self.turns.get(thread_id)
            identity = native.get("turnId") or params.get("turnId") or (turn or {}).get("id")
            previous = self.items.get(thread_id, {}).get(item_key(identity, item_id))
            if previous and native.get("revision", 0) <= previous.get("revision", 0):
                return None
            entry = self.output_accumulators.pop((thread_id, identity, item_id), None)
        if not identity:
            if entry is not None:
                entry[0].abandon()
            return native
        transcripts = self.store.transcripts
        native, accumulator = retain_native_output(
            native, entry[0] if entry else None,
            lambda key, text: transcripts.store_output(thread_id, identity, key, text, replace=True),
            lambda: transcripts.output_writer(thread_id, identity, item_id))
        if accumulator is not None:
            writer = accumulator.due_writer()
            if writer is not None:
                try:
                    writer.flush()
                except OSError:
                    logging.getLogger(__name__).exception("Could not write streamed Muse output")
            with self.lock:
                self.output_accumulators[(thread_id, identity, item_id)] = (accumulator, identity)
        else:
            with self.lock:
                self.output_published.pop((thread_id, identity, item_id), None)
        return native

    def _replace_turn_item(self, thread_id, turn_id, native, turn=None):
        """Show ``native`` in its turn, keeping the turn's settled status for the item."""
        if turn is None:
            turn = self.turns.get(thread_id)
            if not turn or turn["id"] != turn_id:
                turn = self.background_turns.get(thread_id, {}).get(turn_id)
        if not turn:
            return
        item = self._item(native)
        index = next((i for i, old in enumerate(turn["items"]) if old["id"] == item["id"]), None)
        if index is not None:
            turn["items"][index] = {**item, "status": turn["items"][index].get("status", item["status"])}

    def _render_outputs_locked(self, thread_id):
        """Show every streamed character received so far; deltas between renders are batched."""
        for (owner, _, item_id), (accumulator, turn_id) in self.output_accumulators.items():
            native = self.items.get(owner, {}).get(item_key(turn_id, item_id)) if owner == thread_id else None
            if native is not None and accumulator.unrendered:
                apply_display(native, "visibleOutput", *accumulator.render())
                self._replace_turn_item(thread_id, turn_id, native)

    def _output_sequence(self, native):
        """Number a tool item's display in the order it was captured. Called under the lock."""
        if native.get("kind") not in {"agentMessage", "reasoning", "workflow"}:
            self.last_output_sequence = max(self.last_output_sequence + 1, time.time_ns())
            native["outputSequence"] = self.last_output_sequence
        return native

    def refresh_outputs(self, thread_id):
        """Publish streamed output received since the last display, so a read shows all of it.

        The events are marked ``outputRefresh``; one that arrives after its item
        finished is ignored.
        """
        if not self.output_accumulators:
            return
        refreshed = []
        with self.lock:
            for (owner, _, item_id), (accumulator, turn_id) in self.output_accumulators.items():
                native = self.items.get(owner, {}).get(item_key(turn_id, item_id)) if owner == thread_id else None
                if native is None or not accumulator.unrendered:
                    continue
                apply_display(native, "visibleOutput", *accumulator.render())
                self.output_published[(owner, turn_id, item_id)] = time.monotonic()
                self._replace_turn_item(thread_id, turn_id, native)
                refreshed.append((turn_id, self._item(self._output_sequence(native))))
        for turn_id, item in refreshed:
            self._emit("item/started", thread_id, turnId=turn_id, item=copy.deepcopy(item), outputRefresh=True)

    def _take_outputs(self, thread_id, turn_id):
        """Detach the streamed outputs of a turn's unfinished items. Called under the lock."""
        taken = []
        for key in [key for key, entry in self.output_accumulators.items()
                    if key[0] == thread_id and entry[1] == turn_id]:
            accumulator, _ = self.output_accumulators.pop(key)
            self.output_published.pop(key, None)
            taken.append((key[2], accumulator))
        return taken

    @staticmethod
    def _publish_outputs(taken):
        """Publish detached outputs outside the lock; return their final displays and records."""
        return [(item_id, *finished_display(accumulator)) for item_id, accumulator in taken]

    def _apply_outputs(self, thread_id, turn, finished):
        """Show published outputs in their items and turn. Called under the lock."""
        for item_id, display, record in finished:
            native = self.items.get(thread_id, {}).get(item_key(turn["id"], item_id))
            if native is None:
                continue
            apply_display(native, "visibleOutput", display, record)
            self._replace_turn_item(thread_id, turn["id"], native, turn)

    def _finish(self, thread_id, status, error=None):
        with self.lock:
            current = self.turns.get(thread_id)
            taken = self._take_outputs(thread_id, current["id"]) if current else []
        # Output files are published before the turn ends, outside the adapter lock.
        finished = self._publish_outputs(taken)
        with self.lock:
            turn = self.turns.pop(thread_id, None)
            if not turn:
                return
            self._apply_outputs(thread_id, turn, finished)
            turn_event = self.turn_events.pop(turn["id"], None)
            if turn_event is not None:
                turn_event.set()
            self.active_request_ids.pop(thread_id, None)
            turn["status"] = status
            for item in turn["items"]:
                if item.get("status") == "inProgress":
                    if status == "completed" and item.get("nativeKind") == "workflow":
                        continue  # Foreground completion does not settle a background workflow.
                    item["status"] = "completed" if status == "completed" else status
            if error:
                turn["error"] = {"message": str(error)}
            self.completed[thread_id] = copy.deepcopy(turn)
            self.terminal_turns.setdefault(thread_id, set()).add(turn["id"])
            if any(i.get("nativeKind") == "workflow" and i.get("status") == "inProgress" for i in turn["items"]):
                self.background_turns.setdefault(thread_id, {})[turn["id"]] = self.completed[thread_id]
            # Requests of this turn end with it; a background turn's stay answerable.
            self.requests = {k: v for k, v in self.requests.items()
                             if v["thread"] != thread_id or v.get("turn") not in {None, turn["id"]}}
        self._persist_session_state(thread_id)
        self._emit("turn/completed", thread_id, turn=copy.deepcopy(turn))

    _item = staticmethod(native_item_view)

    def _message(self, thread_id, generation, message):
        if self.generations.get(thread_id) is not generation:
            return
        method, params = message.get("method"), message.get("params") or {}
        if method == "disconnected":
            self._shutdown(thread_id)
            self._finish(thread_id, "failed", params.get("error", "Muse disconnected."))
            return
        if "id" in message:
            if method in {"approval/request", "userInput/request"} and params.get("sessionId") == self.native.get(thread_id):
                self.connections[thread_id].write({"id": message["id"], "result": {}})
                method = method + "ed"
            else:
                self.connections[thread_id].write({"id": message["id"], "error": {"code": -32601, "message": "Unsupported client request"}})
                return
        if params.get("sessionId") != self.native.get(thread_id):
            return
        # Retain native generation/identity checks, but do not drop telemetry
        # merely because it belongs to replay or an already-finished UI turn.
        native_id = self.native[thread_id]
        run_or_capture_write(lambda: self.usage.capture(thread_id, native_id, method, params), required=False)
        if method == "session/contextUsage" and type(params.get("usedTokens")) is int and params["usedTokens"] >= 0:
            with self.lock:
                self.context_used[thread_id] = params["usedTokens"]
        collector = self._replay_collectors.get(thread_id)
        if collector is not None and thread_id not in self.ready:
            collector.observe_event({"method": method, "params": params})
            return
        if method == "session/closed":
            self._shutdown(thread_id)
            self._finish(thread_id, "failed", "Muse unloaded the session. Send again to resume.")
            return
        # A cursor can carry several kinds of event; do not order opaque cursors.
        cursor = params.get("viewCursor")
        key = (method, cursor,
               params.get("approvalId") or params.get("userInputId") or params.get("itemId") or params.get("item", {}).get("itemId"),
               params.get("currentRequirementId", {}).get("sourceIndex"),
               params.get("change", {}).get("kind"),
               params.get("change", {}).get("requirementId", {}).get("sourceIndex"))
        if cursor:
            if key in self.seen[thread_id]:
                return
            self.seen[thread_id].add(key)
        if method == "view/gap":
            self._shutdown(thread_id)
            self._finish(thread_id, "failed", "Muse lost conversation events. Stop and resume the session before continuing.")
            return
        if method == "turn/started":
            identity = params.get("turnId")
            if isinstance(identity, str) and identity and thread_id in self.ready:
                self._start_turn(thread_id, {"id": identity, "status": "inProgress", "items": []})
            return
        if method in {"item/started", "item/updated", "item/completed"} and params.get("item", {}).get("kind") == "compaction":
            native = params["item"]
            owner = native.get("turnId")
            if native.get("status") not in {None, "inProgress"} and thread_id in self.ready:
                after = native.get("tokensAfter")
                self._settle_compaction(thread_id, native.get("outcome") or native.get("status"),
                                        after=after if type(after) is int else None)
            if owner and native.get("itemId") and thread_id in self.ready:
                item = self._item(native)
                with self.lock:
                    for turn in (self.completed.get(thread_id), self.turns.get(thread_id)):
                        if turn and turn["id"] == owner:
                            existing = next((entry for entry in turn["items"] if entry["id"] == item["id"]), None)
                            if existing is None:
                                turn["items"].append(item)
                            else:
                                existing.update(item)
                self._emit("item/completed" if method == "item/completed" else "item/started",
                           thread_id, turnId=owner, item=item)
            return
        if method in {"item/started", "item/updated", "item/completed", "item/delta"}:
            if thread_id in self.ready:
                self._update_item(thread_id, method, params)
            return
        # Approvals and questions can arrive after the foreground turn ended, from a
        # background workflow or a provider-initiated continuation. They belong to
        # their own native turn and stay answerable while the host runs.
        if method in {"approval/requested", "approval/updated", "userInput/requested"}:
            if thread_id in self.ready:
                self._permission(thread_id, method, params)
            return
        if method in {"approval/resolved", "userInput/settled"}:
            native_req = params.get("approvalId") or params.get("userInputId")
            with self.lock:
                self.settled.add((thread_id, native_req))
            self._resolve(thread_id, native_req)
            self._persist_session_state(thread_id)
            return
        turn = self.turns.get(thread_id)
        if not turn:
            return  # Native history replay is already in our persisted display mirror.
        if params.get("turnId") and params["turnId"] != turn["id"]:
            return
        if method == "turn/completed":
            status = {"completed": "completed", "failed": "failed", "cancelled": "interrupted"}.get(params.get("terminal"), "failed")
            error = (params.get("error") or {}).get("message") or params.get("reason")
            if status == "completed" and not any(i.get("type") == "agentMessage" and i.get("text", "").strip() or
                                                i.get("type") == "mcpToolCall" for i in turn["items"]):
                status, error = "failed", "Muse completed without a response. Check workspace trust, login, and hook configuration."
            self._finish(thread_id, status, error)
        elif method == "turn/unqueued":
            # A reclaimed queued submission never runs; no turn/completed follows.
            self._finish(thread_id, "interrupted", "Muse withdrew this queued message before it ran. Send it again to continue.")

    def _update_item(self, thread_id, method, params):
        try:
            self._apply_item_update(thread_id, method, params)
        finally:
            # Output batches are written after the adapter lock is released.
            with self.lock:
                writers, self.due_output_writers = self.due_output_writers, []
            for writer in writers:
                try:
                    writer.flush()
                except OSError:
                    logging.getLogger(__name__).exception("Could not write streamed Muse output")

    def _apply_item_update(self, thread_id, method, params):
        persist_needed = False
        snapshot = None
        if method != "item/delta":
            snapshot = self._retain_snapshot(thread_id, params)
            if snapshot is None:
                return
        with self.lock:
            items = self.items[thread_id]
            owners = self.item_owners.setdefault(thread_id, {})
            if method == "item/delta":
                native = items.get(item_key(owners.get(params.get("itemId")), params.get("itemId")))
            else:
                native = snapshot
            if not native or native["kind"] == "userMessage":
                return
            turn = self.turns.get(thread_id)
            identity = native.get("turnId") or params.get("turnId") or (turn or {}).get("id")
            if not turn or identity != turn["id"]:
                turn = self.background_turns.get(thread_id, {}).get(identity)
            if not turn:
                return
            if method == "item/delta":
                field = params.get("field", "text")
                if field == "output":
                    field = "visibleOutput"
                if field == "visibleOutput":
                    # Linear accumulation; the item is republished only when its display is rebuilt.
                    key = (thread_id, identity, native["itemId"])
                    entry = self.output_accumulators.get(key)
                    if entry is None:
                        item_id, transcripts = native["itemId"], self.store.transcripts
                        entry = self.output_accumulators[key] = (OutputAccumulator.resume(
                            native.get(field), native.get(RETENTION_FIELD),
                            lambda: transcripts.output_writer(thread_id, identity, item_id)), identity)
                    entry[0].append(params["delta"])
                    writer = entry[0].due_writer()
                    if writer is not None:
                        self.due_output_writers.append(writer)
                    # Displays are republished in batches, and at least every
                    # OUTPUT_PUBLISH_SECONDS while output keeps arriving.
                    now = time.monotonic()
                    if not entry[0].due() and now - self.output_published.get(key, 0.0) < OUTPUT_PUBLISH_SECONDS:
                        return
                    self.output_published[key] = now
                    apply_display(native, field, *entry[0].render())
                elif not apply_native_delta(native, field, params["delta"]):
                    return
            else:
                previous = items.get(item_key(identity, native["itemId"]))
                if previous and native.get("revision", 0) <= previous.get("revision", 0):
                    return
                native["turnId"] = identity
                items[item_key(identity, native["itemId"])] = native
                owners[native["itemId"]] = identity
                persist_needed = native.get("kind") == "workflow" or method == "item/started"
            item = self._item(self._output_sequence(native))
            index = next((i for i, old in enumerate(turn["items"]) if old["id"] == item["id"]), None)
            if index is None:
                turn["items"].append(item)
            else:
                turn["items"][index] = item
        if persist_needed:
            self._persist_session_state(thread_id)
        self._emit("item/completed" if item["status"] != "inProgress" else "item/started", thread_id,
                   turnId=turn["id"], item=copy.deepcopy(item))

    def _resolve(self, thread_id, native_id):
        with self.lock:
            resolved = [key for key, pending in self.requests.items()
                        if pending["thread"] == thread_id and pending["native_id"] == native_id]
            for key in resolved:
                self.requests.pop(key, None)
        for key in resolved:
            self._emit("serverRequest/resolved", thread_id, requestId=key)

    def _permission(self, thread_id, method, params):
        question = method == "userInput/requested"
        native_id = params.get("userInputId") if question else params["approvalId"]
        identity = (thread_id, native_id)
        if identity in self.settled:
            return
        old = self.request_history.get(identity)
        if method == "approval/updated":
            if not old:
                return  # Native review progress can precede the actionable request.
            params = {**old, **params}
        self.request_history[identity] = copy.deepcopy(params)
        requirement = params.get("currentRequirementId", {})
        if not question and (*identity, requirement.get("sourceIndex")) in self.answered:
            return
        if not question and params.get("change", {}).get("kind") == "stageResolved":
            resolved = params["change"].get("requirementId")
            if not resolved or resolved == requirement:
                self._resolve(thread_id, native_id)
                self._persist_session_state(thread_id)
                return
            # The snapshot already offers the next stage. Native requests can
            # reuse the approval's opening cursor across all requirements.
        self._resolve(thread_id, native_id)
        key = f"muse:{thread_id}:{native_id}:{uuid.uuid4()}"
        choices = {}
        if not question:
            decisions = {"approved": "accept", "approvedForSession": "acceptForSession", "denied": "decline", "abort": "cancel"}
            for choice in params.get("availableChoices", []):
                decision = decisions.get(choice.get("decision"))
                if decision and choice.get("scope") in {"once", "session"}:
                    choices.setdefault(decision, choice["choiceId"])
        with self.lock:
            foreground = self.turns.get(thread_id)
            # The native request names its turn; one without a turn belongs to the
            # foreground turn, or to the session when none is running.
            turn_id = params.get("turnId") or (foreground or {}).get("id")
            if thread_id in self.update_stopping and turn_id in {None, self.update_stopped_turns.get(thread_id)}:
                return  # The native interrupt settles this request with its turn.
            entry = {"thread": thread_id, "native_id": native_id, "request": copy.deepcopy(params),
                     "question": question, "choices": choices, "turn": turn_id}
            self.requests[key] = entry
        self._persist_session_state(thread_id)
        display_method, display = self._approval_display(thread_id, turn_id, entry)
        self.on_event({"id": key, "method": display_method, "params": display})

    def write(self, message):
        pending = self.requests.get(message.get("id"))
        if not pending:
            raise CoordinationError("This Muse request changed or is no longer pending.")
        thread_id, request = pending["thread"], pending["request"]
        result = message.get("result", {})
        cancelled = result.get("decision") == "cancel"
        params = {"sessionId": self.native[thread_id]}
        if pending["question"]:
            params["userInputId"] = pending["native_id"]
            method = "userInput/cancel" if cancelled else "userInput/answer"
            if not cancelled:
                answers = result.get("answers", {})
                if set(answers) != {q["id"] for q in request["questions"]}:
                    raise CoordinationError("Answer every Muse question.")
                params["answers"] = []
                for question in request["questions"]:
                    values = answers[question["id"]].get("answers", [])
                    labels = {o["label"] for o in question["options"]}
                    selection = question.get("selection", {})
                    multiple = selection.get("mode") == "multiple"
                    if not values or any(not isinstance(v, str) or not v.strip() for v in values) or len(values) != len(set(values)):
                        raise CoordinationError("Choose a valid Muse answer.")
                    if all(v in labels for v in values):
                        if not (selection.get("minSelections", 1) <= len(values) <= selection.get("maxSelections", len(labels) if multiple else 1)):
                            raise CoordinationError("Choose the number of answers requested by Muse.")
                        answer = {"selectedLabels": values} if multiple else {"selectedLabel": values[0]}
                    elif len(values) == 1 and len(values[0]) <= 500:
                        answer = {"freeText": values[0]}
                    else:
                        raise CoordinationError("Custom Muse answers must be one response of at most 500 characters.")
                    params["answers"].append({"questionId": question["id"], **answer})
        else:
            choice = pending["choices"].get(result.get("decision"))
            if not choice and cancelled:
                with self.lock:
                    foreground = self.turns.get(thread_id)
                owner = pending.get("turn") or (foreground or {}).get("id")
                if foreground is not None and owner == foreground["id"]:
                    self.request("turn/interrupt", {"threadId": thread_id, "turnId": foreground["id"]})
                    return
                # Cancelling a background turn's request declines it; it never stops
                # unrelated foreground work.
                choice = pending["choices"].get("decline")
                if not choice and owner:
                    self._command(self.connections[thread_id], "turn/interrupt", timeout=2.0,
                                  sessionId=self.native[thread_id], turnId=owner)
                    with self.lock:
                        self.settled.add((thread_id, pending["native_id"]))
                        self.requests.pop(message["id"], None)
                    self._persist_session_state(thread_id)
                    self._emit("serverRequest/resolved", thread_id, requestId=message["id"])
                    return
            if not choice:
                raise CoordinationError("This decision is not offered by Muse.")
            method = "approval/decide"
            params.update(approvalId=pending["native_id"], requirementId=request["currentRequirementId"], choiceId=choice)
        receipt = self._command(self.connections[thread_id], method, **params)
        identity = (thread_id, pending["native_id"])
        with self.lock:
            if pending["question"] or receipt.get("terminal"):
                self.settled.add(identity)
            else:
                self.answered.add((*identity, request["currentRequirementId"]["sourceIndex"]))
            self.requests.pop(message["id"], None)
        self._persist_session_state(thread_id)

    def _shutdown(self, thread_id):
        handover = transport_handover_active(self.store)
        if not handover:
            self._settle_compaction(thread_id, "failed")
        self.ready.discard(thread_id)
        self.generations.pop(thread_id, None)
        connection = self.connections.pop(thread_id, None)
        if connection:
            connection.close()
        if handover:
            return
        with self.lock:
            # Background output ends with the connection; its files are published.
            taken = [(turn, self._take_outputs(thread_id, turn["id"]))
                     for turn in list(self.background_turns.get(thread_id, {}).values())]
        finished = [(turn, self._publish_outputs(entries)) for turn, entries in taken]
        with self.lock:
            for turn, outputs in finished:
                self._apply_outputs(thread_id, turn, outputs)
        for turn in self.background_turns.get(thread_id, {}).values():
            for item in turn["items"]:
                if item.get("status") == "inProgress":
                    item["status"] = "interrupted"
                    self._emit("item/completed", thread_id, turnId=turn["id"], item=copy.deepcopy(item))
        self._persist_session_state(thread_id)

    def close(self):
        self.closed = True
        handover = transport_handover_active(self.store)
        for thread_id in list(self.connections):
            self._shutdown(thread_id)
            if not handover:
                self._finish(thread_id, "interrupted")
        with self.lock:
            entries, self.output_accumulators = self.output_accumulators, {}
            self.output_published.clear()
        if handover:
            # The next runtime continues each streaming file from this checkpoint.
            checkpointed = []
            for (thread_id, _, item_id), (accumulator, turn_id) in entries.items():
                try:
                    if accumulator.checkpoint() is None:
                        continue
                except OSError:
                    logging.getLogger(__name__).exception("Could not checkpoint streamed Muse output")
                    continue
                checkpointed.append((thread_id, item_id, turn_id, accumulator.render()))
            with self.lock:
                for thread_id, item_id, turn_id, (display, record) in checkpointed:
                    native = self.items.get(thread_id, {}).get(item_key(turn_id, item_id))
                    if native is not None:
                        apply_display(native, "visibleOutput", display, record)
                        self._replace_turn_item(thread_id, turn_id, native)
            for thread_id in {thread_id for thread_id, *_ in checkpointed}:
                self._persist_session_state(thread_id)
        for accumulator, _ in entries.values():
            accumulator.abandon()
