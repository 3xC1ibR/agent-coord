"""Kimi Code CLI ACP adapter for Ribbon Field conversations.

Protocol: MoonshotAI/kimi-code packages/acp-server (2026-10-12).
Kimi owns execution, authentication and native history. Ribbon Field retains
its own identity, display history and pending user decisions.
"""
from __future__ import annotations

from .history_persistence import read_history

import copy
import json
import logging
import os
from pathlib import Path
import threading
import time
import uuid

from .acp import (
    ACPConnection,
    ACPReplayCollector,
    advertised_compaction,
    observe_command_catalog,
    accepts_keyword,
    reconcile_replayed_history,
    run_or_capture_write,
    transport_handover_active,
)
from .native_prompt import NativePromptState
from .context import client_environment, coordination_bootstrap
from .kimi_setup import acp_command, ensure_hooks, resolve_runtime
from .kimi_config import kimi_home, model_catalog, read_config, revision
from .kimi_usage import backfill_usage
from .kimi_status import PromptJournal
from .provider_transport import ProviderCommandRejected
from .store import CoordinationError
from .permission_modes import acp_modes, acp_current_mode, legacy_mode, validate_mode


class KimiConnection(ACPConnection):
    label = "Kimi Code CLI"
    sign_in = "Run kimi login on this machine, then try again."

    def __init__(self, store, callback, options, *, command=None):
        owner_environment = {}
        if command is None:
            command, owner_environment = acp_command()
        if options.get("threadId"):
            ensure_hooks()
        removed = {"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AGENT_COORD_DELEGATION_ID", "AGENT_COORD_ZELLIJ_WAKE"}
        env = {k: v for k, v in os.environ.items() if k not in removed and not k.startswith("ZELLIJ")}
        env = client_environment(env, store.database_path, "kimi", session_id=options.get("threadId"))
        env.update(owner_environment)
        super().__init__(
            callback,
            command=command,
            cwd=options["cwd"],
            env=env,
            store=store,
            provider="kimi",
            thread_id=options.get("threadId"),
        )

    def initialize(self):
        result = self.request("initialize", {"protocolVersion": 1,
            "clientInfo": {"name": "ribbon-field", "version": "1.0"},
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                   "terminal": False, "elicitation": {"form": {}}}})
        if (result.get("protocolVersion") not in (1, 2)
                or result.get("agentInfo", {}).get("name") != "Kimi Code CLI"
                or not result.get("agentCapabilities", {}).get("loadSession")):
            raise CoordinationError("Unsupported Kimi ACP runtime. Install the current Kimi Code CLI (@moonshot-ai/kimi-code), then try again.")
        self.capabilities = result["agentCapabilities"]
        self.agent_version = result["agentInfo"].get("version")
        return result


def select_options(option):
    """ACP select options may be grouped; keep native values opaque."""
    for entry in option.get("options", []):
        if "options" in entry:
            yield from select_options(entry)
        elif isinstance(entry.get("value"), str):
            yield entry


def config_option(session, category):
    return next((option for option in session.get("configOptions", [])
                 if option.get("category") == category or option.get("id") == category), {})


def current_settings(session):
    model = config_option(session, "model").get("currentValue")
    thought = config_option(session, "thought_level") or config_option(session, "thinking")
    return model, thought.get("currentValue")


class KimiRPC:
    def __init__(self, store, on_event, *, connection_factory=KimiConnection):
        self.store, self.on_event, self.connection_factory = store, on_event, connection_factory
        self.connections, self.options, self.native, self.generations = {}, {}, {}, {}
        self.turns, self.completed, self.requests, self.settings, self.capabilities = {}, {}, {}, {}, {}
        self.journals = {}
        self.compactions = {}
        self.settling_compactions = set()
        self.session_config = {}
        self.active_request_ids = {}
        self.turn_events = {}
        self._replay_collectors = {}
        # Turns a backend update is stopping; their late requests are refused.
        self.update_stopping = set()
        self.catalog = None
        self.catalog_revision = None
        self.permission_catalogs = {}
        self.effective_permissions = {}
        self.channel_ids = {}
        self.lock, self.catalog_lock = threading.RLock(), threading.Lock()
        self.closed = False
        with store._connection() as db:
            self.initial_prompt = NativePromptState(store, "kimi", db)
            db.execute("CREATE TABLE IF NOT EXISTS kimi_sessions (thread_id TEXT PRIMARY KEY, native_id TEXT NOT NULL, cwd TEXT NOT NULL)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(kimi_sessions)")}
            for column in ("channel", "native_session_id", "turn_id", "request_id", "options_json", "pending_approvals_json"):
                if column not in columns:
                    db.execute(f"ALTER TABLE kimi_sessions ADD COLUMN {column} TEXT")

            self.saved_fork_support = {row[0] for row in db.execute("""SELECT thread_id FROM kimi_sessions
                WHERE json_valid(options_json) AND
                json_type(options_json, '$._capabilities.sessionCapabilities.fork') = 'object'""")}

    def _emit(self, method, thread_id, **params):
        self.on_event({"method": method, "params": {"threadId": thread_id, **params}})

    def _persist_session_state(self, thread_id: str, *, before_submission=False) -> None:
        with self.lock:
            native_id = self.native.get(thread_id)
            options = dict(self.options.get(thread_id) or {})
            cwd = options.get("cwd")
            if not native_id or not cwd:
                return
            connection = self.connections.get(thread_id)
            channel = getattr(connection, "channel", None)
            turn = self.turns.get(thread_id)
            turn_id = turn["id"] if turn else None
            request_id = self.active_request_ids.get(thread_id) if turn_id else None
            options_payload = {
                **options,
                "_compaction": copy.deepcopy(self.compactions.get(thread_id)),
                "_prompt_cursor": self.journals[thread_id].snapshot(request_id) if self.journals.get(thread_id) else None,
                "_settings": list(self.settings.get(thread_id, (None, None))),
                "_capabilities": self.capabilities.get(thread_id) or {},
                "_supports_compaction": self.supports_compaction(thread_id),
                "_effective_permission": self.effective_permissions.get(thread_id),
            }
            approvals_payload = {
                key: copy.deepcopy(value)
                for key, value in self.requests.items()
                if value["thread"] == thread_id
            }
        options_json = json.dumps(options_payload, sort_keys=True)
        approvals_json = json.dumps(approvals_payload, sort_keys=True)

        def write_row():
            with self.store.database_operation("kimi.session_state"), self.store._connection() as db:
                db.execute(
                    """INSERT INTO kimi_sessions (
                        thread_id, native_id, cwd, channel, native_session_id,
                        turn_id, request_id, options_json, pending_approvals_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        native_id = excluded.native_id,
                        cwd = excluded.cwd,
                        channel = excluded.channel,
                        native_session_id = excluded.native_session_id,
                        turn_id = excluded.turn_id,
                        request_id = excluded.request_id,
                        options_json = excluded.options_json,
                        pending_approvals_json = excluded.pending_approvals_json""",
                    (thread_id, native_id, cwd, channel, native_id, turn_id, request_id, options_json, approvals_json),
                )

        if before_submission:
            write_row()
        else:
            run_or_capture_write(write_row, required=True)

    @classmethod
    def _approval_display(cls, thread_id: str, turn_id: str | None, pending: dict) -> tuple[str, dict]:
        request = pending["request"]
        questions = pending["questions"]
        params: dict = {"threadId": thread_id, "turnId": turn_id}
        if questions:
            params.update(questions=questions, allowCancel=True)
            return "item/tool/requestUserInput", params
        tool = request.get("toolCall", {})
        options = [o for o in request.get("options", []) if isinstance(o.get("optionId"), str) and o["optionId"]]
        decisions = {"allow_once": "accept", "allow_always": "acceptForSession", "reject_once": "decline"}
        params.update(
            reason=tool.get("title", "Kimi tool request"),
            command=json.dumps(cls._bounded(tool.get("rawInput", tool.get("content", {}))), indent=2),
            availableDecisions=list(dict.fromkeys(decisions[o["kind"]] for o in options if o.get("kind") in decisions)) + ["cancel"],
        )
        return "item/commandExecution/requestApproval", params

    def attach_channel(self, thread_id, channel, pid, *, returncode=None):
        """Rebind a surviving Kimi ACP channel during CoordinatorProjection.load()."""
        projection = getattr(self.store, "provider_projection", None)
        if not thread_id:
            attached = self.connection_factory.attach(
                self.store, lambda _: None, None, channel, pid, provider="kimi", returncode=returncode
            )
            if returncode is None and projection is not None:
                projection.close_channel(channel)
            return attached

        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT * FROM kimi_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
            prompt_row = None
            if row is not None:
                native_id = row["native_session_id"] or row["native_id"]
                prompt_row = db.execute(
                    "SELECT started FROM native_prompt_initialization WHERE provider='kimi' AND thread_id=? AND native_id=?",
                    (thread_id, native_id),
                ).fetchone()
        if row is None:
            attached = self.connection_factory.attach(
                self.store, lambda _: None, thread_id, channel, pid, provider="kimi", returncode=returncode
            )
            if returncode is None and projection is not None:
                projection.close_channel(channel)
            return attached

        native_id = row["native_session_id"] or row["native_id"]
        cwd = row["cwd"]
        saved_options = json.loads(row["options_json"]) if row["options_json"] else {"cwd": cwd, "permission_mode": "default", "yolo": False}
        operation = saved_options.pop("_compaction", None)
        cursor = saved_options.pop("_prompt_cursor", None)
        saved_settings = tuple(saved_options.pop("_settings", [saved_options.get("model"), saved_options.get("effort")]))
        saved_capabilities = saved_options.pop("_capabilities", {"loadSession": True})
        saved_compaction = saved_options.pop("_supports_compaction", None)
        effective_permission = saved_options.pop("_effective_permission", saved_options.get("permission_mode", "default"))
        active_turn_id = row["turn_id"]
        active_request_id = row["request_id"]
        approvals = json.loads(row["pending_approvals_json"]) if row["pending_approvals_json"] else {}
        saved_history = read_history(self.store, thread_id) if active_turn_id else None

        generation = object()
        connection = self.connection_factory.attach(
            self.store,
            lambda message, tid=thread_id, gen=generation: self._message(tid, gen, message),
            thread_id,
            channel,
            pid,
            provider="kimi",
            returncode=returncode,
        )
        connection.retained_compaction = saved_compaction
        with self.lock:
            self.generations[thread_id] = generation
            self.channel_ids[thread_id] = channel
            self.connections[thread_id] = connection
            self.native[thread_id] = native_id
            self.options[thread_id] = dict(saved_options)
            self.settings[thread_id] = saved_settings
            self.capabilities[thread_id] = saved_capabilities
            self.effective_permissions[thread_id] = effective_permission
            if prompt_row is not None and not prompt_row[0]:
                self.initial_prompt.pending[thread_id] = native_id
            else:
                self.initial_prompt.pending.pop(thread_id, None)

            if active_turn_id:
                existing_turn = next(
                    (
                        copy.deepcopy(t)
                        for t in (saved_history or {}).get("turns", [])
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
                self.journals[thread_id] = PromptJournal.restore(cursor, native_id, cwd, active_request_id)
                if active_request_id:
                    self.active_request_ids[thread_id] = active_request_id
                if operation and operation.get("accepted"):
                    self.compactions[thread_id] = operation
                elif active_request_id:
                    connection.bind_pending_request(
                        active_request_id,
                        on_response=lambda outcome, tid=thread_id, t_id=active_turn_id: self._prompt_done(tid, t_id, outcome),
                    )

            for key, entry in list(approvals.items()):
                if row["channel"] != channel or entry.get("channel", channel) != channel:
                    del approvals[key]
                else:
                    entry["channel"] = channel
                    self.requests[key] = entry

        sessions = getattr(projection, "sessions", None) if projection is not None else None
        if sessions is not None:
            with sessions.lock:
                sessions.loaded.add(thread_id)
                sessions.loaded_clients[thread_id] = "kimi"
                if active_turn_id:
                    sessions.active[thread_id] = active_turn_id
                existing_ids = {r.get("id") for r in sessions.requests.values()}
                for key, entry in approvals.items():
                    if key not in existing_ids:
                        method, params = self._approval_display(thread_id, entry.get("turn_id", active_turn_id), entry)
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
        if active_turn_id and operation and operation.get("accepted"):
            if not self._settle_compaction(thread_id, active_turn_id):
                self._watch_compaction(thread_id, active_turn_id)
        return connection

    def _capture_usage(self, thread_id):
        def record_usage():
            try:
                usage = backfill_usage(self.store, thread_id)
                self._emit("thread/usage/updated", thread_id, usage=usage)
            except Exception:
                # Telemetry must never fail a provider turn or close its transport.
                logging.getLogger(__name__).warning("Could not capture Kimi usage")

        run_or_capture_write(record_usage, required=False)

    def _context_usage(self, thread_id, update):
        if any(type(update.get(key)) is not int or update[key] < 0 for key in ("used", "size")):
            return
        native_id = self.native.get(thread_id)
        if not native_id:
            return

        def record_context():
            try:
                self.store.usage.record_context(
                    thread_id,
                    provider="kimi",
                    native_id=native_id,
                    used=update.get("used"),
                    limit=update.get("size"),
                )
                self._emit(
                    "thread/usage/updated",
                    thread_id,
                    usage=self.store.usage.summary(thread_id, provider="kimi"),
                )
            except Exception:
                logging.getLogger(__name__).warning("Could not capture Kimi context usage")

        run_or_capture_write(record_context, required=False)

    def _history(self, thread_id, *, include_turns=True):
        if not include_turns:
            with self.lock:
                return {"id": thread_id, "turns": [],
                        "status": {"type": "active" if thread_id in self.turns else "idle"}}
        history = read_history(self.store, thread_id)
        if history is None:
            history = {"id": thread_id, "turns": []}
        return self.reconcile_history(thread_id, history)

    def reconcile_history(self, thread_id, history):
        """Reconcile a caller-owned mirror without reading persisted history."""
        with self.lock:
            active = self.turns.get(thread_id)
            latest = active or self.completed.get(thread_id)
            if latest:
                turns = history.setdefault("turns", [])
                index = next((index for index, turn in enumerate(turns) if turn["id"] == latest["id"]), None)
                if index is None:
                    turns.append(copy.deepcopy(latest))
                elif active or turns[index].get("status") not in {"completed", "failed", "interrupted"}:
                    # A terminal mirror can include later events than the
                    # retained completion. Use that cache only for recovery.
                    turns[index] = copy.deepcopy(latest)
            if not active:
                for turn in history.get("turns", []):
                    if turn.get("status") == "inProgress":
                        turn["status"] = "interrupted"
            history["status"] = {"type": "active" if active else "idle"}
            return history

    @staticmethod
    def _options(params):
        mode = params.get("permissionMode") or legacy_mode("kimi", params.get("approvalPolicy") == "never")
        return {"cwd": params["cwd"], "model": params.get("model"),
                "effort": params.get("effort") or params.get("config", {}).get("model_reasoning_effort"),
                "permission_mode": mode, "yolo": mode == "yolo"}

    def permission_modes(self, cwd):
        with self.catalog_lock:
            if cwd in self.permission_catalogs:
                return copy.deepcopy(self.permission_catalogs[cwd])
            probe = self.connection_factory(self.store, lambda message: None, {"cwd": cwd})
            native_id, caps = None, {}
            try:
                caps = probe.initialize()["agentCapabilities"].get("sessionCapabilities", {})
                session = probe.request("session/new", {"cwd": cwd, "mcpServers": []})
                native_id = session["sessionId"]
                catalog = acp_modes(session)
                for entry in catalog:
                    if entry["id"] == "yolo":
                        entry.update(label="Ask When Needed", description="Run routine actions automatically. Kimi can ask about risky actions, questions, and plans.")
                    elif entry["id"] == "auto":
                        entry.update(label="Never Ask", description="Kimi makes unattended decisions. Plans in Plan mode require review.")
                if not catalog:
                    raise CoordinationError("Kimi did not advertise permission modes.")
                self.permission_catalogs[cwd] = catalog
                return copy.deepcopy(catalog)
            finally:
                method = "session/delete" if "delete" in caps else "session/close" if "close" in caps else None
                if native_id and method:
                    try:
                        probe.request(method, {"sessionId": native_id}, timeout=3)
                    except CoordinationError:
                        pass
                probe.close()

    def permission_state(self, thread_id):
        return self.effective_permissions.get(thread_id) if thread_id in self.connections else None

    @staticmethod
    def _select(connection, native_id, session, category, value):
        option = config_option(session, category)
        if value not in [entry["value"] for entry in select_options(option)]:
            raise CoordinationError(f"Kimi does not offer {category} '{value}' for this session.")
        result = connection.request("session/set_config_option", {
            "sessionId": native_id, "configId": option["id"], "value": value})
        if not isinstance(result.get("configOptions"), list):
            raise CoordinationError("Kimi did not return updated session settings. Update Kimi Code CLI.")
        if config_option(result, category).get("currentValue") != value:
            raise CoordinationError(f"Kimi did not apply the selected {category}.")
        return result

    def apply_settings(self, thread_id, previous, selected):
        if thread_id in self.turns or any(r["thread"] == thread_id for r in self.requests.values()):
            raise ProviderCommandRejected("Settle the active Kimi turn or decision before changing settings.")
        previous, selected = self._options(previous), self._options(selected)
        if previous == selected:
            return
        catalog = self.cached_models()
        if (catalog and selected.get("model") != previous.get("model") and previous.get("model")
                and all(entry["model"] != previous["model"] for entry in catalog)):
            # A retired model cannot initialize the existing native session.
            # Reload that same session with the validated replacement.
            self._connection(thread_id, selected, repair=True)
            return
        connection = self._connection(thread_id, previous)
        session = self.session_config.get(thread_id)
        if session is None:
            # A retained transport can have effective values without the native option descriptions.
            self._shutdown(thread_id)
            connection = self._connection(thread_id, previous)
            session = self.session_config[thread_id]
        native = self.native[thread_id]
        prior_model, prior_effort = current_settings(session)
        try:
            if selected["model"] and selected["model"] != prior_model:
                session = self._select(connection, native, session, "model", selected["model"])
            if selected["effort"] and current_settings(session)[1] != selected["effort"]:
                option = config_option(session, "thought_level") or config_option(session, "thinking")
                session = self._select(connection, native, session, option.get("id", "thinking"), selected["effort"])
            if selected["permission_mode"] != acp_current_mode(session):
                session = self._select(connection, native, session, "mode", selected["permission_mode"])
        except Exception:
            # A provider may have accepted the model before denying its effort. Reopen the
            # same native session with the saved selection before it accepts another prompt.
            self._shutdown(thread_id)
            self._connection(thread_id, {**previous, "model": prior_model, "effort": prior_effort})
            raise
        self.options[thread_id] = selected
        self.session_config[thread_id] = session
        self.settings[thread_id] = current_settings(session)
        self.effective_permissions[thread_id] = acp_current_mode(session)
        self._persist_session_state(thread_id)

    def _options_match(self, thread_id, options) -> bool:
        saved = self.options.get(thread_id)
        if saved is None:
            return False
        resolved_model, resolved_effort = self.settings.get(thread_id, (None, None))
        return {
            **saved,
            "model": saved.get("model") or resolved_model,
            "effort": saved.get("effort") or resolved_effort,
        } == {
            **options,
            "model": options.get("model") or resolved_model,
            "effort": options.get("effort") or resolved_effort,
        }

    def _connection(self, thread_id, options, *, repair=False):
        local = model_catalog(read_config(kimi_home() / "config.toml")[1])
        if local:
            model = options.get("model")
            selected = next((m for m in local if m["id"] == model or not model and m["isDefault"]), None)
            if model and not selected:
                raise CoordinationError("Kimi does not offer the selected model.")
            if selected and options.get("effort") and options["effort"] not in {
                    e["reasoningEffort"] for e in selected["supportedReasoningEfforts"]}:
                raise CoordinationError("Kimi does not offer the selected effort for this model.")
        current = self.connections.get(thread_id)
        if current and (repair or current.process.poll() is not None or not self._options_match(thread_id, options)):
            self._shutdown(thread_id)
            current = None
        if current:
            return current
        with self.store._connection() as db:
            row = db.execute("SELECT native_id, native_session_id, cwd FROM kimi_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
        if row and row["cwd"] != options["cwd"]:
            raise CoordinationError("Kimi sessions keep their original workspace. Start a new session in the new directory.")
        generation = object()
        self.generations[thread_id] = generation
        self.channel_ids[thread_id] = str(uuid.uuid4())
        connection = self.connection_factory(self.store,
            lambda message: self._message(thread_id, generation, message), {**options, "threadId": thread_id})
        self.connections[thread_id] = connection
        try:
            initialized = connection.initialize()
            self.capabilities[thread_id] = initialized["agentCapabilities"]
            params = {"cwd": options["cwd"], "mcpServers": []}
            method = "session/new"
            saved_native = (row["native_session_id"] or row["native_id"]) if row else None
            collector = None
            if saved_native:
                self.native[thread_id] = saved_native
                caps = self.capabilities[thread_id]
                mirror = read_history(self.store, thread_id) or {}
                intact = bool(mirror.get("turns")) and not mirror.get("historyUnavailable") and all(
                    turn.get("status") in {"completed", "interrupted", "failed"} and turn.get("items") for turn in mirror["turns"])
                if not repair and "resume" in caps.get("sessionCapabilities", {}) and intact:
                    method = "session/resume"
                elif caps.get("loadSession"):
                    method = "session/load"
                else:
                    raise CoordinationError("This Kimi runtime cannot resume saved sessions. Update Kimi Code CLI.")
                params["sessionId"] = saved_native
                collector = ACPReplayCollector(thread_id, provider="kimi", unknown_empty_tool_result=False)
                self._replay_collectors[thread_id] = collector
            try:
                session = connection.request(method, params)
            finally:
                self._replay_collectors.pop(thread_id, None)
            native_id = saved_native if saved_native else session.get("sessionId")
            if not isinstance(native_id, str) or not native_id:
                raise CoordinationError("Kimi did not return a native session identity.")
            self.native[thread_id] = native_id
            # Persist before setting changes so retries never replace a native conversation.
            with self.store._connection() as db:
                db.execute(
                    """INSERT INTO kimi_sessions (thread_id, native_id, cwd, channel, native_session_id)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        native_id = excluded.native_id,
                        cwd = excluded.cwd,
                        channel = excluded.channel,
                        native_session_id = excluded.native_session_id""",
                    (thread_id, native_id, options["cwd"], getattr(connection, "channel", None), native_id),
                )
                self.initial_prompt.bind(db, thread_id, native_id, resumed=saved_native is not None)
            if collector is not None:
                replayed_turns = collector.finalize()
                if reconcile_replayed_history(self.store, self.on_event, thread_id, replayed_turns):
                    self.initial_prompt.confirm(thread_id)
            if options.get("model"):
                session = self._select(connection, native_id, session, "model", options["model"])
            if options.get("effort"):
                thought = config_option(session, "thought_level") or config_option(session, "thinking")
                session = self._select(connection, native_id, session, thought.get("id", "thinking"), options["effort"])
            mode = options["permission_mode"]
            validate_mode(mode, acp_modes(session))
            session = self._select(connection, native_id, session, "mode", mode)
            if acp_current_mode(session) != mode:
                raise CoordinationError("Kimi did not apply the selected permission mode; no turn was started.")
            self.effective_permissions[thread_id] = mode
            self.session_config[thread_id] = session
            self.settings[thread_id] = current_settings(session)
            self.options[thread_id] = dict(options)
            self._persist_session_state(thread_id)
            if saved_native:
                self._capture_usage(thread_id)
            return connection
        except Exception:
            self._shutdown(thread_id)
            raise

    def _models(self, *, allow_probe=True):
        with self.catalog_lock:
            path = kimi_home() / "config.toml"
            try:
                runtime = revision(Path(resolve_runtime()))
            except CoordinationError:
                runtime = None
            key = revision(path), runtime
            if self.catalog is not None and self.catalog_revision == key:
                return copy.deepcopy(self.catalog)
            local = model_catalog(read_config(path)[1])
            if local:
                self.catalog, self.catalog_revision = local, key
                return copy.deepcopy(local)
            if not allow_probe:
                return None
            root = self.store.database_path.parent / "providers" / "kimi"
            root.mkdir(parents=True, exist_ok=True)
            probe = self.connection_factory(self.store, lambda message: None, {"cwd": str(root)})
            native_id, caps = None, {}
            try:
                caps = probe.initialize()["agentCapabilities"].get("sessionCapabilities", {})
                session = probe.request("session/new", {"cwd": str(root), "mcpServers": []})
                native_id = session["sessionId"]
                models = list(select_options(config_option(session, "model")))
                default_model = current_settings(session)[0]
                catalog = []
                for entry in models:
                    # Thinking choices describe only the selected model. Probe
                    # each on a disposable session, never a user's conversation.
                    session = self._select(probe, native_id, session, "model", entry["value"])
                    thought = config_option(session, "thought_level") or config_option(session, "thinking")
                    catalog.append({"id": entry["value"], "model": entry["value"],
                        "displayName": entry.get("name", entry["value"]), "description": entry.get("description", ""),
                        "isDefault": entry["value"] == default_model,
                        "defaultReasoningEffort": thought.get("currentValue"),
                        "supportedReasoningEfforts": [{"reasoningEffort": e["value"], "description": e.get("name", e["value"])}
                                                       for e in select_options(thought)]})
                if not catalog:
                    raise CoordinationError("Kimi did not advertise any models. Configure a model in Kimi Code CLI.")
                self.catalog, self.catalog_revision = catalog, key
                return copy.deepcopy(catalog)
            finally:
                if native_id:
                    method = "session/delete" if "delete" in caps else "session/close" if "close" in caps else None
                    if method:
                        try:
                            probe.request(method, {"sessionId": native_id}, timeout=3)
                        except CoordinationError:
                            pass
                probe.close()

    def cached_models(self):
        return self._models(allow_probe=False)

    def steering_supported(self, thread_id):
        capabilities = self.capabilities.get(thread_id, {})
        return capabilities.get("_meta", {}).get("ribbon-field/conditional-steer") == 1

    def supports_fork(self, thread_id):
        if thread_id in self.capabilities:
            return "fork" in self.capabilities[thread_id].get("sessionCapabilities", {})
        return thread_id in self.saved_fork_support

    def _fork(self, thread_id, params):
        connection = self._connection(thread_id, self._options(params))
        if (not self.supports_fork(thread_id) or thread_id in self.turns or
                any(r["thread"] == thread_id for r in self.requests.values())):
            raise ProviderCommandRejected("Kimi requires an idle source and advertised native fork support.")
        history = self._history(thread_id)
        last = (history.get("turns") or [{}])[-1].get("id")
        if last != params.get("lastTurnId"):
            raise ProviderCommandRejected("Kimi source history changed before the fork.")
        result = connection.request("session/fork", {"sessionId": self.native[thread_id],
            "cwd": self.options[thread_id]["cwd"], "mcpServers": []})
        native_id = result.get("sessionId")
        if not isinstance(native_id, str) or not native_id or native_id == self.native[thread_id]:
            raise CoordinationError("Kimi did not return a distinct native fork identity.")
        child_id = str(uuid.uuid4())
        with self.store._connection() as db:
            db.execute("INSERT INTO kimi_sessions(thread_id,native_id,cwd,native_session_id) VALUES(?,?,?,?)",
                       (child_id, native_id, self.options[thread_id]["cwd"], native_id))
        if "close" in self.capabilities[thread_id].get("sessionCapabilities", {}):
            connection.request("session/close", {"sessionId": native_id})
        model, effort = current_settings(result)
        return {"thread": {**history, "id": child_id}, "model": model, "reasoningEffort": effort}

    def supports_compaction(self, thread_id):
        connection = self.connections.get(thread_id)
        supported = advertised_compaction(connection, self.native.get(thread_id))
        if supported is None and getattr(connection, "agent_version", None) == "2.2.0":
            # This version dispatches compact through its ACP builtin table.
            return True
        return supported if supported is not None else getattr(connection, "retained_compaction", None)

    def request(self, method, params=None):
        if self.closed:
            raise CoordinationError("Kimi connection is closed. Restart Ribbon Field.")
        params = params or {}
        thread_id = params.get("threadId")
        if method == "model/list":
            return {"data": self._models()}
        if method == "thread/start":
            thread_id = str(uuid.uuid4())
            self._connection(thread_id, self._options(params))
            model, effort = self.settings[thread_id]
            return {"thread": self._history(thread_id), "model": model, "reasoningEffort": effort}
        if method in {"thread/resume", "thread/read"}:
            include_turns = not params.get("excludeTurns", False) if method == "thread/resume" else params.get("includeTurns", True)
            return {"thread": self._history(thread_id, include_turns=include_turns)}
        if method in {"thread/archive", "thread/unarchive", "thread/name/set"}:
            if method == "thread/archive":
                self._shutdown(thread_id)
            return {}
        if method == "thread/fork":
            return self._fork(thread_id, params)
        if method == "turn/steer" and self.steering_supported(thread_id):
            with self.lock:
                current = self.turns.get(thread_id)
                if not current or current["id"] != params.get("expectedTurnId"):
                    raise ProviderCommandRejected("The active Kimi turn changed before steering.")
                channel = self.connections[thread_id]
                native = self.native[thread_id]
                request_id = self.active_request_ids[thread_id]
            # The negotiated owner compares the original ACP request identity
            # atomically with steering. It may never fall through to submit.
            receipt = str(uuid.uuid5(uuid.NAMESPACE_URL, thread_id + "/steer/" + (params.get("requestId") or str(uuid.uuid4()))))
            blocks = []
            for part in params["input"]:
                if part["type"] == "image":
                    header, data = part["url"].split(",", 1)
                    blocks.append({"type": "image", "mimeType": header[5:].split(";")[0], "data": data})
                else:
                    blocks.append(part)
            result = channel.request("_ribbon/steer", {"sessionId": native, "expectedRequestId": request_id,
                "input": blocks, "requestId": receipt})
            if result.get("accepted") is not True or result.get("promptRequestId") != request_id:
                raise ProviderCommandRejected("Kimi declined steering on the selected turn.")
            item = {"type": "userMessage", "id": receipt, "content": params["input"]}
            with self.lock:
                if not any(prior["id"] == receipt for prior in current["items"]):
                    current["items"].append(item)
            self._emit("item/completed", thread_id, turnId=current["id"], item=item)
            return {"turnId": current["id"]}
        if method == "turn/steer":
            raise CoordinationError("Kimi does not support steering here. Queue the message or stop the turn first.")
        if method in {"turn/start", "thread/compact/start"}:
            compact = method == "thread/compact/start"
            if thread_id in self.turns:
                raise CoordinationError("A Kimi turn is already running.")
            self.update_stopping.discard(thread_id)
            if any(r["thread"] == thread_id for r in self.requests.values()):
                raise CoordinationError("Answer the pending Kimi request before submitting another prompt.")
            connection = self._connection(thread_id, self._options(params))
            if compact and hasattr(connection, "retained_compaction") and self.supports_compaction(thread_id) is None:
                # The previous coordinator did not preserve the ACP command catalog.
                # Reopen this idle native session to establish its capabilities.
                self._shutdown(thread_id)
                connection = self._connection(thread_id, self._options(params))
            if compact and not self.supports_compaction(thread_id):
                raise ProviderCommandRejected("This Kimi runtime did not advertise /compact.")
            prompt = []
            initial = not compact and thread_id in self.initial_prompt.pending
            changes = None if compact else self.store.threads.observe_context(thread_id, initial=initial)
            if initial:
                prompt.append({"type": "text", "text": coordination_bootstrap(self.store, thread_id)})
            elif changes:
                prompt.append({"type": "text", "text": "Updated coordination context: " + json.dumps(changes, sort_keys=True)})
            for part in params["input"]:
                if part["type"] == "text":
                    prompt.append({"type": "text", "text": part["text"]})
                elif part["type"] == "image":
                    if not self.capabilities.get(thread_id, {}).get("promptCapabilities", {}).get("image"):
                        raise CoordinationError("This Kimi runtime does not support image input.")
                    header, data = part["url"].split(",", 1)
                    prompt.append({"type": "image", "mimeType": header[5:].split(";")[0], "data": data})
            turn = {"id": str(uuid.uuid4()), "status": "inProgress", "items": [
                {"id": str(uuid.uuid4()), "type": "userMessage", "content": params["input"]}]}
            if compact:
                turn["trigger"] = {"kind": "contextCompaction"}
            request_id = str(uuid.uuid4())
            journal = PromptJournal(self.native[thread_id], self.options[thread_id]["cwd"])
            if self.steering_supported(thread_id):
                journal.expected_prompt_id = request_id
            with self.lock:
                self.turns[thread_id] = turn
                self.turn_events[turn["id"]] = threading.Event()
                self.active_request_ids[thread_id] = request_id
                self.journals[thread_id] = journal
                if compact:
                    self.compactions[thread_id] = {"phase": "requested", "accepted": False,
                                                   "source": "manual", "id": request_id}
            try:
                self._persist_session_state(thread_id, before_submission=True)
            except Exception as exc:
                with self.lock:
                    self.turns.pop(thread_id, None)
                    self.turn_events.pop(turn["id"], None)
                    self.active_request_ids.pop(thread_id, None)
                    self.journals.pop(thread_id, None)
                    self.compactions.pop(thread_id, None)
                raise ProviderCommandRejected("Kimi prompt admission could not be saved.") from exc
            self._emit("turn/started", thread_id, turn=copy.deepcopy(turn))
            try:
                submit_kwargs = {"request_id": request_id} if accepts_keyword(connection.submit, "request_id") else {}
                use_on_response = accepts_keyword(connection.submit, "on_response")
                if use_on_response:
                    submit_kwargs["on_response"] = lambda outcome, tid=thread_id, t_id=turn["id"]: self._prompt_done(tid, t_id, outcome)
                payload = {"sessionId": self.native[thread_id], "prompt": prompt}
                if self.steering_supported(thread_id):
                    payload["_meta"] = {"ribbon-field/prompt-id": request_id}
                future = connection.submit("session/prompt", payload, **submit_kwargs)
                if not use_on_response:
                    future.add_done_callback(lambda result: self._prompt_done(thread_id, turn["id"], result))
            except Exception as exc:
                self._finish(thread_id, "failed", str(exc))
                raise
            return {"turn": copy.deepcopy(turn)}
        if method == "turn/interrupt":
            with self.lock:
                turn = self.turns.get(thread_id)
                if not turn or turn["id"] != params["turnId"]:
                    raise CoordinationError("The active Kimi turn changed or finished.")
                pending_approval = any(value["thread"] == thread_id for value in self.requests.values())
                if params.get("runtimeUpdate"):
                    if pending_approval:
                        raise CoordinationError("Kimi is waiting for an approval or answer; the update did not stop this turn.")
                    self.update_stopping.add(thread_id)
                turn_id = turn["id"]
                turn_event = self.turn_events.setdefault(turn_id, threading.Event())
                connection = self.connections.get(thread_id)
                native_id = self.native.get(thread_id)
            settled = False
            if connection is not None and native_id is not None:
                try:
                    connection.write({"method": "session/cancel", "params": {"sessionId": native_id}})
                except CoordinationError:
                    pass
                if isinstance(connection, ACPConnection) and not pending_approval:
                    settled = turn_event.wait(timeout=2.0)
            if not settled:
                self._finish(thread_id, "interrupted", expected_turn_id=turn_id)
                self._shutdown(thread_id)
            return {}
        raise CoordinationError(f"Kimi does not support {method}.")

    def _prompt_done(self, thread_id, turn_id, future):
        with self.lock:
            if self.turns.get(thread_id, {}).get("id") != turn_id:
                return
            journal = self.journals.get(thread_id)

        def finish(status, error=None):
            self._finish(thread_id, status, error, expected_turn_id=turn_id)

        try:
            reason = future.result().get("stopReason", "end_turn")
            with self.lock:
                turn = self.turns.get(thread_id, {})
                compact = turn.get("trigger", {}).get("kind") == "contextCompaction"
            if not compact:
                run_or_capture_write(lambda: self.initial_prompt.confirm(thread_id), required=True)
            error = journal.failure() if journal else None
            if error:
                finish("failed", error)
            elif reason in {"max_tokens", "max_turn_requests"}:
                finish("failed", "Kimi reached " + reason.replace("_", " ") + ". Send a message to continue.")
            elif reason in {"cancelled", "canceled"}:
                finish("interrupted")
            elif reason != "end_turn":
                finish("failed", f"Kimi stopped the prompt ({reason}). Check the response and Kimi Code CLI logs before retrying.")
            elif compact or (journal and journal.compaction().get("phase")):
                with self.lock:
                    if self.turns.get(thread_id) is not turn:
                        return
                    detail = "\n".join(item["text"] for item in turn["items"] if item.get("type") == "agentMessage")
                if compact and detail.startswith(("/compact failed:", "Unknown ACP command:")):
                    finish("failed", "Kimi declined the compaction command.")
                    return
                operation = journal.compaction(self.compactions.get(thread_id)) if journal else {"phase": "unknown"}
                operation.update(id=self.active_request_ids.get(thread_id), accepted=True,
                                 deadline=time.time() + 300)
                with self.lock:
                    if self.turns.get(thread_id) is not turn:
                        return
                    self.compactions[thread_id] = operation
                self._persist_session_state(thread_id)
                if not self._settle_compaction(thread_id, turn_id):
                    self._watch_compaction(thread_id, turn_id)
            elif not any((item.get("type") == "agentMessage" and item.get("text", "").strip())
                         or item.get("type") == "mcpToolCall"
                         for item in self.turns.get(thread_id, {}).get("items", [])):
                finish("failed", "Kimi ended the prompt without a response or a terminal error from ACP. "
                       "Check Kimi Code CLI status and logs before continuing.")
            else:
                finish("completed")
        except Exception as exc:
            finish("failed", (journal.failure() if journal else None) or str(exc))

    def _watch_compaction(self, thread_id, turn_id):
        event = self.turn_events[turn_id]

        def monitor():
            while not self.closed and not event.wait(.25):
                if self._settle_compaction(thread_id, turn_id):
                    return

        threading.Thread(target=monitor, name="kimi-compaction", daemon=True).start()

    def _settle_compaction(self, thread_id, turn_id):
        with self.lock:
            turn = self.turns.get(thread_id)
            if not turn or turn["id"] != turn_id or self.closed:
                return True
            journal = self.journals.get(thread_id)
            prior = self.compactions.get(thread_id)
            if not prior or not prior.get("accepted"):
                return False
        operation = journal.compaction(prior) if journal else {**prior, "phase": "unknown"}
        phase = operation.get("phase")
        if phase not in {"completed", "cancelled", "unknown"} and time.time() >= operation["deadline"]:
            phase = operation["phase"] = "unknown"
        terminal = phase in {"completed", "cancelled", "unknown"}
        with self.lock:
            if self.turns.get(thread_id) is not turn or self.compactions.get(thread_id) is not prior:
                return False
            if turn_id in self.settling_compactions:
                return True
            if terminal:
                self.settling_compactions.add(turn_id)
            self.compactions[thread_id] = operation
            if terminal:
                detail = {"completed": "Kimi completed context compaction.",
                          "cancelled": "Kimi cancelled context compaction.",
                          "unknown": "Kimi compaction ended without a verifiable terminal record."}[phase]
                item = {"id": turn_id + "-compaction", "type": "contextCompaction", "detail": detail,
                        "outcome": phase, "trigger": operation.get("source")}
                item.update({k: operation[k] for k in ("tokensBefore", "tokensAfter", "compactedCount") if k in operation})
                if not any(entry["id"] == item["id"] for entry in turn["items"]):
                    turn["items"].append(item)
        if terminal:
            self._emit("item/completed", thread_id, turnId=turn_id, item=item)
            self._finish(thread_id, {"completed": "completed", "cancelled": "interrupted", "unknown": "failed"}[phase],
                         None if phase == "completed" else detail, expected_turn_id=turn_id)
        elif operation != prior:
            self._persist_session_state(thread_id)
        return terminal

    def _finish(self, thread_id, status, error=None, *, expected_turn_id=None):
        with self.lock:
            if expected_turn_id is not None and self.turns.get(thread_id, {}).get("id") != expected_turn_id:
                return
            turn = self.turns.pop(thread_id, None)
            if not turn:
                return
            turn_event = self.turn_events.pop(turn["id"], None)
            if turn_event is not None:
                turn_event.set()
            self.active_request_ids.pop(thread_id, None)
            self.journals.pop(thread_id, None)
            self.compactions.pop(thread_id, None)
            self.settling_compactions.discard(turn["id"])
            turn["status"] = status
            for item in turn["items"]:
                if item.get("status") == "inProgress":
                    item["status"] = "completed" if status == "completed" else status
            if error:
                turn["error"] = copy.deepcopy(error) if isinstance(error, dict) else {"message": str(error)}
            # A concurrent read can arrive before the browser event handler
            # persists completion. Keep the last snapshot so disk lag never
            # changes a successful turn into an interrupted, incomplete one.
            self.completed[thread_id] = copy.deepcopy(turn)
        if len(turn["items"]) > 1 and turn.get("trigger", {}).get("kind") != "contextCompaction":
            run_or_capture_write(lambda: self.initial_prompt.confirm(thread_id), required=True)
        self._persist_session_state(thread_id)
        self._capture_usage(thread_id)
        self._emit("turn/completed", thread_id, turn=copy.deepcopy(turn))

    def _message(self, thread_id, generation, message):
        if self.generations.get(thread_id) is not generation:
            return
        method, params = message.get("method"), message.get("params", {})
        if method == "disconnected":
            self._finish(thread_id, "failed", params.get("error"))
            return
        connection = self.connections.get(thread_id)
        if not connection:
            return
        if observe_command_catalog(connection, method, params):
            return
        if params.get("sessionId") != self.native.get(thread_id):
            if "id" in message:
                connection.write({"id": message["id"], "error": {"code": -32602, "message": "Unknown session"}})
            return
        if "id" in message:
            if method in {"session/request_permission", "elicitation/create"}:
                try:
                    self._permission(thread_id, message, generation)
                except (CoordinationError, KeyError, TypeError, ValueError) as exc:
                    connection.write({"id": message["id"], "error": {"code": -32602, "message": str(exc)}})
            else:
                connection.write({"id": message["id"], "error": {"code": -32601, "message": "Unsupported client request"}})
            return
        if method != "session/update":
            return
        update = params.get("update", {})
        kind = update.get("sessionUpdate")
        if kind == "usage_update":
            # Kimi sends this after settling session/prompt, outside display
            # turns. The generation and native-session checks still apply.
            self._context_usage(thread_id, update)
            return
        if kind == "config_option_update":
            self.settings[thread_id] = current_settings(update)
        collector = self._replay_collectors.get(thread_id)
        if collector is not None and thread_id not in self.turns:
            collector.observe(update)
            return
        with self.lock:
            turn = self.turns.get(thread_id)
            if not turn:
                return  # Resume history outside session/load must not duplicate Ribbon Field's display mirror.
            if kind in {"agent_message_chunk", "agent_thought_chunk"}:
                content = update.get("content", {})
                if content.get("type") != "text":
                    return
                item_type = "agentMessage" if kind == "agent_message_chunk" else "reasoning"
                item = turn["items"][-1] if turn["items"] else {}
                if item.get("type") != item_type:
                    item = {"id": str(uuid.uuid4()), "type": item_type,
                            **({"text": ""} if item_type == "agentMessage" else {"summary": [""]})}
                    turn["items"].append(item)
                if item_type == "agentMessage":
                    item["text"] += content.get("text", "")
                else:
                    item["summary"][0] += content.get("text", "")
            elif kind in {"tool_call", "tool_call_update"}:
                item_id = update.get("toolCallId")
                if not item_id:
                    return
                item = next((i for i in turn["items"] if i["id"] == item_id), None)
                if item is None:
                    item = {"id": item_id, "type": "mcpToolCall", "tool": update.get("title", "Kimi tool"),
                            "arguments": {}, "status": "inProgress"}
                    turn["items"].append(item)
                if "title" in update:
                    item["tool"] = update["title"][:1000]
                if "rawInput" in update:
                    item["arguments"] = self._bounded(update["rawInput"])
                if "rawOutput" in update or "content" in update:
                    item["result"] = self._bounded(update.get("rawOutput", update.get("content")))
                if "status" in update:
                    item["status"] = {"pending": "inProgress", "in_progress": "inProgress"}.get(update["status"], update["status"])
            else:
                return
            snapshot, turn_id = copy.deepcopy(item), turn["id"]
        self._emit("item/completed" if snapshot.get("status") in {"completed", "failed"} else "item/started",
                   thread_id, turnId=turn_id, item=snapshot)

    @staticmethod
    def _bounded(value):
        encoded = json.dumps(value, ensure_ascii=False)
        return value if len(encoded) <= 64000 else encoded[:64000] + "…"

    def _permission(self, thread_id, message, generation):
        request = message["params"]
        questions = []
        turn_id = (self.turns.get(thread_id) or {}).get("id")
        params = {"threadId": thread_id, "turnId": turn_id}
        elicitation = message["method"] == "elicitation/create"
        if elicitation:
            if request.get("mode") != "form":
                raise CoordinationError("Only Kimi question forms are supported.")
            for key, schema in request["requestedSchema"]["properties"].items():
                multiple = schema.get("type") == "array"
                entries = schema.get("items", {}).get("anyOf", []) if multiple else schema.get("oneOf", [])
                if not entries or any(not isinstance(entry.get("const"), str) for entry in entries):
                    raise CoordinationError("Unsupported Kimi question form.")
                questions.append({"id": key, "question": schema.get("description") or schema.get("title") or key,
                    "allowCustomAnswer": False, "multiSelect": multiple,
                    "options": [{"value": e["const"], "label": e.get("title", e["const"])} for e in entries]})
        else:
            tool = request.get("toolCall", {})
            options = [o for o in request.get("options", []) if isinstance(o.get("optionId"), str) and o["optionId"]]
            if tool.get("title") == "AskUserQuestion":
                text = "\n".join(c["content"].get("text", "") for c in tool.get("content", [])
                                  if c.get("type") == "content" and c.get("content", {}).get("type") == "text")
                questions = [{"id": tool["toolCallId"], "question": text or "Choose an option", "allowCustomAnswer": False,
                              "options": [{"value": o["optionId"], "label": o.get("name", o["optionId"])} for o in options]}]
            else:
                decisions = {"allow_once": "accept", "allow_always": "acceptForSession", "reject_once": "decline"}
                params.update(reason=tool.get("title", "Kimi tool request"),
                    command=json.dumps(self._bounded(tool.get("rawInput", tool.get("content", {}))), indent=2),
                    availableDecisions=list(dict.fromkeys(decisions[o["kind"]] for o in options if o.get("kind") in decisions)) + ["cancel"])
        if elicitation and not questions:
            raise CoordinationError("Kimi sent an empty question form.")
        if questions:
            params.update(questions=questions, allowCancel=True)
        with self.lock:
            if self.generations.get(thread_id) is not generation:
                raise CoordinationError("The Kimi connection changed before the request was registered.")
            channel = getattr(self.connections[thread_id], "channel", None) or self.channel_ids[thread_id]
            key = f"kimi:{channel}:{thread_id}:{json.dumps(message['id'])}"
            if key in self.requests:
                return
            if thread_id in self.update_stopping:
                raise CoordinationError("This Kimi turn is stopping for a backend update.")
            self.requests[key] = {"thread": thread_id, "channel": channel, "turn_id": turn_id, "id": message["id"], "request": request,
                                  "elicitation": elicitation, "questions": questions}
        self._persist_session_state(thread_id)
        self.on_event({"id": key, "method": "item/tool/requestUserInput" if questions else "item/commandExecution/requestApproval", "params": params})

    def write(self, message):
        pending = self.requests.get(message.get("id"))
        if not pending:
            raise CoordinationError("This Kimi request is no longer pending.")
        result = message.get("result", {})
        request, questions = pending["request"], pending["questions"]
        cancelled = result.get("decision") == "cancel"
        content, selected = {}, None
        if questions and not cancelled:
            answers = result.get("answers", {})
            if set(answers) != {q["id"] for q in questions}:
                raise CoordinationError("Answer each Kimi question before submitting.")
            for question in questions:
                values = answers[question["id"]].get("answers", [])
                available = {o["value"] for o in question["options"]}
                if (not values or any(value not in available for value in values)
                        or len(values) != len(set(values)) or not question.get("multiSelect") and len(values) != 1):
                    raise CoordinationError("Choose the options offered by Kimi.")
                content[question["id"]] = values if question.get("multiSelect") else values[0]
            if not pending["elicitation"]:
                selected = content[questions[0]["id"]]
        elif not questions and not cancelled:
            kind = {"accept": "allow_once", "acceptForSession": "allow_always", "decline": "reject_once"}.get(result.get("decision"))
            selected = next((o["optionId"] for o in request.get("options", []) if kind and o.get("kind") == kind), None)
            if not selected:
                raise CoordinationError("This decision is not offered by Kimi.")
        if pending["elicitation"]:
            reply = {"action": "cancel"} if cancelled else {"action": "accept", "content": content}
        else:
            reply = {"outcome": {"outcome": "selected", "optionId": selected} if selected else {"outcome": "cancelled"}}
        with self.lock:
            connection = self.connections.get(pending["thread"])
            if (self.requests.get(message["id"]) is not pending or connection is None or
                    (getattr(connection, "channel", None) or self.channel_ids.get(pending["thread"])) != pending.get("channel")):
                raise CoordinationError("The Kimi decision belongs to an earlier connection.")
            connection.write({"id": pending["id"], "result": reply})
            self.requests.pop(message["id"], None)
        self._persist_session_state(pending["thread"])

    def _shutdown(self, thread_id):
        self.generations.pop(thread_id, None)
        self.session_config.pop(thread_id, None)
        connection = self.connections.pop(thread_id, None)
        handover = transport_handover_active(self.store)
        if connection:
            if not handover:
                with self.lock:
                    retired = [key for key, entry in self.requests.items() if entry["thread"] == thread_id]
                    for key in retired:
                        del self.requests[key]
                for key in retired:
                    self._emit("serverRequest/resolved", thread_id, requestId=key)
            if not handover and "close" in self.capabilities.get(thread_id, {}).get("sessionCapabilities", {}) and thread_id in self.native:
                try:
                    connection.request("session/close", {"sessionId": self.native[thread_id]}, timeout=3)
                except CoordinationError:
                    pass
            connection.close()
            if not handover:
                self._persist_session_state(thread_id)
                self._capture_usage(thread_id)

    def close(self):
        self.closed = True
        handover = transport_handover_active(self.store)
        for thread_id in list(self.connections):
            if handover:
                connection = self.connections.pop(thread_id, None)
                if connection is not None:
                    connection.close()
            else:
                self._finish(thread_id, "interrupted")
                self._shutdown(thread_id)
