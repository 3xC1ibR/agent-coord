"""Claude Code stream-json transport, normalized to the browser event contract.

Protocol references: T3 Code's ClaudeAdapterV2 and Anthropic's Python Agent SDK
query/transport. Use the installed CLI so the runtime stays dependency-free.
Each conversation owns its process; Claude owns the resumable native transcript.
"""
from __future__ import annotations

from . import application_context
from . import history_persistence
from .provider_transport import ProviderCommandRejected
from .history_persistence import read_history

import copy
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import subprocess
import threading
import time
import uuid
import weakref
from collections import deque
from concurrent.futures import Future, TimeoutError
from functools import lru_cache
from pathlib import Path

from .context import client_environment
from .browser_persistence import BrowserPersistence
from .claude_usage import ClaudeUsage, message_times, native_id as usage_native_id
from .store import CoordinationError
from . import claude_background, instruction_bindings
from .organization import app_agent_creators
from .permission_modes import CLAUDE_MODES, legacy_mode, validate_mode
from .schedules import unattended_scheduled_thread

DANGEROUS_REMOVAL = re.compile(r"Dangerous \w+ operation ")
UNATTENDED_REFUSAL = (
    "Ribbon Field refused this command automatically, and no part of it ran. Claude Code requires a "
    "person's approval for it even with full access, and nobody attends this conversation. "
    "Claude Code's reason: {reason}. Run the other parts of the command separately. If the removal belongs "
    "to your assignment, first resolve the target in its own command, check the printed path, and pass that "
    "literal path. If the target is your working directory or contains it, change to a directory outside it "
    "in a separate command first. If the removal is still refused, leave the target in place and report it. "
    "Do not remove it by other means.")


@lru_cache(maxsize=16)
def _supports_prompt_file(command, executable_revision):
    # The option is hidden from --help on some supported releases. An omitted
    # required argument tests the parser without opening a provider session.
    try:
        probe = subprocess.run([*command, "--append-system-prompt-file"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5,
                               text=True, errors="replace")
    except (OSError, subprocess.TimeoutExpired):
        return True
    # Only a definite parser rejection permits exposing instructions in argv.
    return "unknown option '--append-system-prompt-file'" not in probe.stdout.lower()


def _prompt_arguments(command, directory, thread_id, instructions):
    executable = shutil.which(command[0])
    if executable:
        metadata = Path(executable).stat()
        if not _supports_prompt_file(tuple(command), (executable, metadata.st_ino, metadata.st_mtime_ns)):
            if instruction_bindings.contains_thread_instructions(instructions):
                # Inline arguments are visible in the process list.
                raise CoordinationError("This Claude Code version cannot read a private system prompt file. "
                                        "Update Claude Code to use thread system instructions.")
            return ["--append-system-prompt", instructions]
    if not thread_id or Path(thread_id).name != thread_id or thread_id in {".", ".."}:
        raise CoordinationError("Invalid Claude prompt file identity.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / (thread_id + ".txt")
    content = instructions.encode("utf-8")
    try:
        mode = path.lstat().st_mode
        if stat.S_ISREG(mode) and stat.S_IMODE(mode) == 0o600 and path.read_bytes() == content:
            return ["--append-system-prompt-file", str(path)]
    except FileNotFoundError:
        pass
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temporary:
        staging = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.flush()
            os.replace(staging, path)
        finally:
            staging.unlink(missing_ok=True)
    return ["--append-system-prompt-file", str(path)]


def _claude_chrome_default_enabled(environment) -> bool:
    """Report the user's Claude in Chrome default; print mode needs an explicit --chrome.

    Interactive Claude applies claudeInChromeDefaultEnabled itself. Read it per
    launch because the user can toggle it with /chrome between launches.
    """
    directory = environment.get("CLAUDE_CONFIG_DIR")
    path = Path(directory).expanduser() / ".claude.json" if directory else Path.home() / ".claude.json"
    try:
        with path.open(encoding="utf-8") as handle:
            return json.load(handle).get("claudeInChromeDefaultEnabled") is True
    except (OSError, ValueError, AttributeError):
        return False


class ClaudeConnection:
    def __init__(self, store, callback, options, *, command=None):
        self.store = store
        self.callback = callback
        self.thread_id = options["threadId"]
        self.lock = threading.Lock()
        self.pending = {}
        self.errors = deque(maxlen=12)
        self.closed = False
        self.channel = "claude:" + self.thread_id + ":" + uuid.uuid4().hex
        command = command or ["claude"]
        args = list(command)
        args += ["--print", "--input-format", "stream-json", "--output-format", "stream-json",
                 "--verbose", "--include-partial-messages", "--permission-prompt-tool", "stdio"]
        native_id = options.get("nativeId") or options["threadId"]
        if options.get("forkPath"):
            args += ["--resume", options["forkPath"], "--fork-session", "--session-id", native_id]
        else:
            args += ["--resume" if options.get("resume") else "--session-id", native_id]
        if options.get("probe"):
            # Capability discovery sends no prompts and must not register a
            # phantom work thread through SessionStart/SessionEnd hooks.
            args += ["--settings", json.dumps({"disableAllHooks": True}), "--no-session-persistence"]
        # Do not inherit a parent's bypass mode or disable the user's hooks/settings.
        mode = options.get("permission_mode") or legacy_mode("claude", options.get("yolo"))
        validate_mode(mode, CLAUDE_MODES)
        args += ["--permission-mode", mode]
        if mode == "bypassPermissions":
            args += ["--allow-dangerously-skip-permissions"]
        if options.get("model") and options["model"] != "default":
            args += ["--model", options["model"]]
        if options.get("effort"):
            args += ["--effort", options["effort"]]
        # The child inherits CLAUDE_CONFIG_DIR from os.environ. Capability
        # probes never connect browser tools.
        if not options.get("probe") and _claude_chrome_default_enabled(os.environ):
            args += ["--chrome"]
        if options.get("primaryAgent") and not options.get("probe"):
            # Repeated on creation, --resume and --fork-session launches.
            args += ["--agent", options["primaryAgent"]]
        if options.get("developerInstructions"):
            args += _prompt_arguments(command, store.database_path.parent / "prompts",
                                      self.thread_id, options["developerInstructions"])
        env = {k: v for k, v in os.environ.items() if not k.startswith("ZELLIJ") and k not in {
            "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CODEX_THREAD_ID", "AGENT_COORD_SESSION_ID",
            "AGENT_COORD_DELEGATION_ID", "AGENT_COORD_ZELLIJ_WAKE",
        }}
        # Print mode accepts a shell API key even when interactive Claude has
        # rejected it. Browser conversations should use the user's Claude login.
        env.pop("ANTHROPIC_API_KEY", None)
        env = client_environment(env, store.database_path, "claude", session_id=options["threadId"])
        if options.get("developerInstructions"):
            env["AGENT_COORD_APP_PROMPT"] = "1"
        projection = getattr(store, "provider_projection", None)
        if projection is not None:
            self.readers = []
            self.process = projection.open(self.channel, args, env, options["cwd"], self._message,
                                           provider="claude", thread_id=self.thread_id)
            return
        try:
            self.process = subprocess.Popen(args, cwd=options["cwd"], env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1, start_new_session=True)
        except OSError as exc:
            from .provider_transport import ProviderLaunchRejected
            if isinstance(exc, FileNotFoundError) and Path(options["cwd"]).is_dir():
                raise ProviderLaunchRejected(f"Cannot start Claude Code: {exc}. Install Claude Code and run claude auth login.") from exc
            raise ProviderLaunchRejected(f"Cannot start Claude Code: {exc}") from exc
        self.readers = [threading.Thread(target=self._read, daemon=True),
                        threading.Thread(target=self._stderr, daemon=True)]
        for reader in self.readers:
            reader.start()

    def write(self, message, *, answer_key=None):
        projection = getattr(self.store, "provider_projection", None)
        if projection is not None:
            projection.write(self.channel, message, answer_key=answer_key)
            return
        with self.lock:
            if self.closed or self.process.poll() is not None:
                raise CoordinationError("Claude Code disconnected. Send again to resume the conversation.")
            try:
                self.process.stdin.write(json.dumps(message) + "\n")
                self.process.stdin.flush()
            except (OSError, ValueError) as exc:
                raise CoordinationError("Connection to Claude Code was lost.") from exc

    def control(self, subtype, *, timeout=30, **values):
        request_id, future = str(uuid.uuid4()), Future()
        with self.lock:
            self.pending[request_id] = future
        try:
            self.write({"type": "control_request", "request_id": request_id,
                        "request": {"subtype": subtype, **values}})
            return future.result(timeout=timeout)
        except TimeoutError as exc:
            raise CoordinationError(f"Claude Code did not respond to {subtype}.") from exc
        finally:
            with self.lock:
                self.pending.pop(request_id, None)

    def _stderr(self):
        for line in self.process.stderr:
            self.errors.append(line.rstrip()[-1000:])

    def _notify(self, message):
        try:
            self.callback(message)
        except Exception as exc:
            # A consumer failure is not EOF. Keep draining the provider so a
            # transient bookkeeping error cannot discard its later result.
            self.errors.append(f"Claude event handler failed: {type(exc).__name__}: {exc}")
            logging.getLogger(__name__).exception(
                "Claude callback failed: thread=%s frame=%s process_status=%s",
                self.thread_id, message.get("type"), self.process.poll())

    @classmethod
    def attach(cls, store, callback, thread_id, channel, pid):
        connection = cls.__new__(cls)
        connection.store, connection.callback, connection.thread_id = store, callback, thread_id
        connection.lock, connection.pending = threading.Lock(), {}
        connection.errors, connection.closed, connection.readers = deque(maxlen=12), False, []
        connection.channel = channel
        connection.process = store.provider_projection.attach(channel, pid, connection._message,
                                                               provider="claude", thread_id=thread_id)
        return connection

    def _message(self, message):
        if message.get("type") == "control_response":
            response = message.get("response", {})
            with self.lock:
                future = self.pending.get(response.get("request_id"))
                if future and not future.done():
                    def complete():
                        if future.done():
                            return
                        if response.get("subtype") == "error":
                            future.set_exception(CoordinationError(str(response.get("error"))))
                        else:
                            future.set_result(response.get("response") or {})
                    projection = getattr(self.store, "provider_projection", None)
                    projection.after_commit(complete) if projection is not None else complete()
        else:
            # Projection errors must fail its transaction and retain the cursor.
            self.callback(message)

    def _read(self):
        try:
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        continue
                    if message.get("type") == "control_response":
                        response = message.get("response", {})
                        with self.lock:
                            future = self.pending.get(response.get("request_id"))
                            if future and not future.done():
                                if response.get("subtype") == "error":
                                    future.set_exception(CoordinationError(str(response.get("error"))))
                                else:
                                    future.set_result(response.get("response") or {})
                    else:
                        self._notify(message)
                except (ValueError, TypeError, KeyError) as exc:
                    self.errors.append(str(exc))
        except (OSError, ValueError) as exc:
            if not self.closed:
                self.errors.append(f"Claude output read failed: {type(exc).__name__}: {exc}")
                logging.getLogger(__name__).exception("Claude output read failed: thread=%s", self.thread_id)
        finally:
            with self.lock:
                for future in self.pending.values():
                    if not future.done():
                        future.set_exception(CoordinationError("Claude Code disconnected. " + "\n".join(self.errors)))
            if not self.closed:
                self._notify({"type": "disconnected", "error": "\n".join(self.errors)})

    def close(self):
        self.closed = True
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


class ClaudeRPC:
    """Translate Claude lifecycle and tool permission frames for BrowserSessions."""

    def __init__(self, store, on_event, *, connection_factory=ClaudeConnection):
        self.store, self.on_event = store, on_event
        self.connection_factory = connection_factory
        self.lock = threading.RLock()
        self.connections, self.options, self.turns, self.requests = {}, {}, {}, {}
        self.completed = {}
        # Starting, reusing and releasing one conversation's process are
        # serialized per conversation, never across all of them.
        self.connection_locks = {}
        self.blocks = {}
        self.confirmed_blocks = {}
        self.started = set()
        self.persistence = BrowserPersistence(context=lambda: self.store.connection_timeout(0))
        self.catalog = None
        self.closed = False
        self.effective_permissions = {}
        self.turn_events = {}
        self.interrupted_turns = {}
        # The latest background task notification observed while idle; it
        # names the trigger of the native continuation turn that follows.
        self.idle_triggers = {}
        # Live background tasks of each attached process. A process attached
        # from a coordinator that did not record them has no entry.
        self.background = {}
        self.stream_messages = {}
        transcripts = getattr(store, "transcripts", None)
        if transcripts is not None:
            # Recovers times for Claude frames journaled before observation stamps.
            # The transcript store holds its store weakly; keep that ownership.
            store_ref = weakref.ref(store)
            transcripts.live_message_times = lambda thread_id: message_times(store_ref(), thread_id)
        with store._connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS claude_sessions (thread_id TEXT PRIMARY KEY, started INTEGER NOT NULL DEFAULT 0)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(claude_sessions)")}
            if "fork_path" not in columns:
                db.execute("ALTER TABLE claude_sessions ADD COLUMN fork_path TEXT")
            if "native_id" not in columns:
                db.execute("ALTER TABLE claude_sessions ADD COLUMN native_id TEXT")
            claude_background.initialize(db)
        self.usage = ClaudeUsage(store, on_event)

    def _emit(self, method, thread_id, **params):
        self.on_event({"method": method, "params": {"threadId": thread_id, **params}})

    def _catalog(self, result):
        models = result.get("models")
        if models:
            self.catalog = [{"model": m["value"], "displayName": m.get("displayName", m["value"]),
                             "resolvedModel": m.get("resolvedModel"), "isDefault": m["value"] == "default",
                             "supportedReasoningEfforts": [{"reasoningEffort": e} for e in m.get("supportedEffortLevels", [])],
                             "defaultReasoningEffort": None} for m in models]

    def _connection_lock(self, thread_id):
        with self.lock:
            return self.connection_locks.setdefault(thread_id, threading.Lock())

    def _connection(self, thread_id, options):
        with self._connection_lock(thread_id):
            return self._open_connection(thread_id, options)

    def release(self, thread_id):
        """Stop an idle conversation's Claude Code process and its MCP servers.

        The next turn or prewarm starts a new process that resumes the session.
        A running turn, pending permission request or live background task
        keeps the process.
        """
        with self._connection_lock(thread_id):
            with self.lock:
                if (thread_id in self.turns or self.background_active(thread_id)
                        or any(request[0] == thread_id for request in self.requests.values())):
                    return False
                connection = self.connections.pop(thread_id, None)
            if connection is not None:
                connection.close()
        return True

    def background_active(self, thread_id):
        """Whether ending this conversation's process could lose background work."""
        with self.lock:
            connection = self.connections.get(thread_id)
            if connection is None or connection.process.poll() is not None:
                return False
            entry = self.background.get(thread_id)
            # Without a record, only the process knows whether it has any.
            return entry is None or bool(entry["live"])

    def background_threads(self):
        """Conversations whose running process has reported live background tasks."""
        with self.lock:
            return [thread_id for thread_id, entry in self.background.items()
                    if entry["live"] and thread_id in self.connections
                    and self.connections[thread_id].process.poll() is None]

    def report_lost_background_work(self):
        """Wake each conversation whose process ended with live background tasks."""
        with self.lock:
            attached = {self.background[thread_id]["channel"]: connection.process.poll() is None
                        for thread_id, connection in self.connections.items() if thread_id in self.background}
        return claude_background.report_lost(self.store, attached)

    def _record_background(self, thread_id, connection):
        """Start recording one process; its channel names it across coordinators."""
        entry = self.background[thread_id] = {
            "channel": getattr(connection, "channel", None) or uuid.uuid4().hex, "live": {}, "stopped": {}}
        return entry

    def _track_background(self, thread_id, message):
        connection, entry = self.connections.get(thread_id), self.background.get(thread_id)
        # A process being closed reports its own tasks as stopped. Its saved
        # tasks stay as they were, because that is what the close interrupts.
        if connection is None or getattr(connection, "closed", False):
            return
        changed = message.get("subtype") == "background_tasks_changed"
        if entry is None:
            if not changed:
                return  # Only a complete set establishes what an unrecorded process runs.
            entry = self._record_background(thread_id, connection)
        now = time.time()
        if changed:
            tasks = claude_background.live_tasks(message)
        elif message.get("type") == "disconnected":
            # Tasks that stopped as the process exited are part of the loss.
            exiting = {task_id: stop["task"] for task_id, stop in entry["stopped"].items()
                       if now - stop["at"] <= claude_background.EXIT_STOP_SECONDS}
            tasks = {**exiting, **entry["live"]}
        else:
            status = message.get("status") or (message.get("patch") or {}).get("status")
            task = entry["live"].get(message.get("task_id"))
            if task is not None and status in claude_background.STOPPED:
                entry["stopped"] = {task_id: stop for task_id, stop in entry["stopped"].items()
                                    if now - stop["at"] <= claude_background.EXIT_STOP_SECONDS}
                entry["stopped"][message["task_id"]] = {"at": now, "task": task}
            return
        if tasks != entry["live"]:
            entry["live"] = tasks
            channel = entry["channel"]
            self.persistence.submit(lambda: claude_background.save(self.store, thread_id, channel, tasks), key=thread_id)

    def prewarm(self, thread_id):
        """Start Claude Code for an opened conversation before its next message.

        A turn that starts meanwhile waits for this start and reuses it.
        """
        with self.lock:
            options = self.options.get(thread_id)
            if self.closed or options is None or thread_id in self.connections or thread_id in self.turns:
                return False
            options = dict(options)
        self._connection(thread_id, self._bound_options(thread_id, options))
        return True

    def _bound_options(self, thread_id, options):
        """Apply the thread's pinned instructions and primary agent from storage."""
        binding = instruction_bindings.load(self.store, thread_id)
        options = dict(options)
        options["developerInstructions"] = instruction_bindings.compose(self.store, thread_id, binding)
        options["instructionRevision"] = binding.revision if binding else None
        options["primaryAgent"] = binding.primary_agent if binding else None
        if binding is not None:
            instruction_bindings.verify_primary_agent(binding, options["cwd"], self.store)
        return options

    def _open_connection(self, thread_id, options):
        current = self.connections.get(thread_id)
        # Retained processes may still have the previous build's startup prefix.
        # A compatible upgrade must not retire a healthy session for that alone.
        # The pinned revision is compared instead: a bound thread never reuses
        # a process started with a different prompt file or primary agent.
        def comparable(values):
            return {key: value for key, value in {**values, "developerInstructions": None}.items()
                    if value is not None or key not in {"instructionRevision", "primaryAgent"}}
        previous = comparable(self.options.get(thread_id, {}))
        if current and (current.process.poll() is not None or previous != comparable(options)):
            current.close()
            self.connections.pop(thread_id, None)
            current = None
        if current is None:
            with self.store._connection() as db:
                row = db.execute("SELECT started, fork_path, native_id FROM claude_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
            started = thread_id in self.started or bool(row and row["started"])
            current = self.connection_factory(self.store, lambda m: self._message(thread_id, m),
                {**options, "threadId": thread_id, "resume": started,
                 "nativeId": row["native_id"] if row and row["native_id"] else thread_id,
                 "forkPath": row["fork_path"] if row and not started else None})
            with self.lock:
                self._record_background(thread_id, current)
                self.connections[thread_id] = current
            self.options[thread_id] = dict(options)
            try:
                self._catalog(current.control("initialize"))
            except Exception:
                current.close()
                self.connections.pop(thread_id, None)
                raise
        return current

    def _history(self, thread_id, *, include_turns=True):
        if not include_turns:
            with self.lock:
                return {"id": thread_id, "turns": [],
                        "status": {"type": "active" if thread_id in self.turns else "idle"}}
        return self._read_history(thread_id)

    def _fork(self, thread_id, params):
        with self.lock:
            if thread_id in self.turns or any(r[0] == thread_id for r in self.requests.values()):
                raise CoordinationError("Wait for the running Claude turn and pending input to finish before forking.")
            started_in_memory = thread_id in self.started
        history = self._read_history(thread_id)
        with self.store._connection() as db:
            source = db.execute("SELECT * FROM claude_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
        if source is None:
            raise CoordinationError("Fork requires a Claude conversation created in Ribbon Field.")
        child_id = str(uuid.uuid4())
        snapshot = None
        snapshot_created = False
        started = started_in_memory or bool(source["started"])
        if started or source["fork_path"]:
            # Freeze the native transcript now, including tool/context data
            # absent from display history. Claude performs the actual branch
            # on first input; --resume <snapshot> never follows later parent
            # turns, even after restart or when forking an unused fork.
            try:
                if started:
                    session_id = str(uuid.UUID(source["native_id"] or thread_id))
                    root = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude"))
                    paths = list((root / "projects").glob(f"*/{session_id}.jsonl"))
                    if len(paths) != 1:
                        raise ValueError("Native transcript is missing or ambiguous")
                    path = paths[0]
                else:
                    path = Path(source["fork_path"])
                content = path.read_bytes()
                entries = [json.loads(line) for line in content.splitlines() if line.strip()]
                if not any(isinstance(e, dict) and e.get("type") in {"user", "assistant"}
                           and not e.get("isSidechain") for e in entries):
                    raise ValueError("Native transcript has no conversation messages")
                latest = history.get("turns", [])[-1:] or [{}]
                prompt = next((i for i in latest[0].get("items", []) if i.get("type") == "userMessage"), None)
                if prompt and not any(isinstance(e, dict) and e.get("uuid") == prompt["id"] for e in entries):
                    raise ValueError("Native transcript has not saved the latest turn yet")
                directory = self.store.database_path.parent / "claude-forks"
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                snapshot = directory / f"{child_id}.jsonl"
                with snapshot.open("xb") as stream:
                    snapshot_created = True
                    os.chmod(snapshot, 0o600)
                    stream.write(content)
            except (OSError, ValueError) as exc:
                if snapshot_created:
                    snapshot.unlink(missing_ok=True)
                raise CoordinationError(f"Cannot fork Claude history: {exc}. Retry after its transcript is saved.") from exc
        elif history.get("turns"):
            raise CoordinationError("Cannot fork Claude history before its native transcript has been saved.")
        turns = copy.deepcopy(history.get("turns", []))
        fork_history = {**history, "id": child_id, "turns": turns}
        try:
            save_fn = getattr(history_persistence, "save_history", None)
            if save_fn is not None:
                with self.store._connection() as db:
                    db.execute("INSERT INTO claude_sessions (thread_id, fork_path, native_id) VALUES (?, ?, ?)",
                               (child_id, str(snapshot) if snapshot else None, child_id))
                save_fn(self.store, child_id, {"id": child_id, "turns": turns})
            else:
                prepared_history = history_persistence.prepare_history(fork_history)
                history_persistence.stage_history(self.store, prepared_history)
                with self.store._connection() as db:
                    db.execute("INSERT INTO claude_sessions (thread_id, fork_path, native_id) VALUES (?, ?, ?)",
                               (child_id, str(snapshot) if snapshot else None, child_id))
                    history_persistence.publish_history(db, child_id, prepared_history)
        except Exception:
            try:
                with self.store._connection() as db:
                    db.execute("DELETE FROM claude_sessions WHERE thread_id = ?", (child_id,))
            except Exception:
                pass
            if snapshot is not None:
                snapshot.unlink(missing_ok=True)
            raise
        options = self._options(params)
        return {"thread": fork_history, "model": options["model"], "reasoningEffort": options["effort"]}

    def _read_history(self, thread_id):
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

    def discard_persisted_completion(self, thread_id, terminal_turns):
        """Release only the completion represented by a committed snapshot."""
        with self.lock:
            completed = self.completed.get(thread_id)
            if completed is not None and terminal_turns.get(completed["id"]) == completed["status"]:
                self.completed.pop(thread_id)

    @staticmethod
    def _options(params):
        mode = params.get("permissionMode") or legacy_mode("claude", params.get("approvalPolicy") == "never")
        return {"cwd": params["cwd"], "model": params.get("model") or "default",
                "effort": params.get("effort") or params.get("config", {}).get("model_reasoning_effort"),
                "permission_mode": mode, "yolo": mode == "bypassPermissions",
                "developerInstructions": params.get("developerInstructions", "")}

    def permission_modes(self, cwd):
        return copy.deepcopy(CLAUDE_MODES)

    def permission_state(self, thread_id):
        return self.effective_permissions.get(thread_id) if thread_id in self.connections else None

    def request(self, method, params=None):
        if self.closed:
            raise CoordinationError("Claude connection is closed. Restart the UI.")
        params = params or {}
        thread_id = params.get("threadId")
        if method in {"config/read", "skills/list"}:
            # Read native configuration/capabilities for this workspace without
            # creating a persisted conversation or sending a model prompt.
            probe = self.connection_factory(self.store, lambda m: None,
                {"threadId": str(uuid.uuid4()), "cwd": params["cwd"], "model": params.get("model"), "probe": True})
            try:
                initialized = probe.control("initialize")
                self._catalog(initialized)
                if method == "skills/list":
                    return {"data": [{"name": command["name"], "description": command.get("description", ""),
                                      "scope": "claude"} for command in initialized.get("commands", [])
                                     if isinstance(command.get("name"), str) and command["name"]]}
                applied = probe.control("get_settings").get("applied", {})
                if not applied.get("model"):
                    raise CoordinationError("Claude Code did not report its effective model. Update Claude Code and retry.")
                return {"config": {"model": applied["model"], "model_reasoning_effort": applied.get("effort")}}
            finally:
                probe.close()
        if method == "model/list":
            if self.catalog is None:
                probe = self.connection_factory(self.store, lambda m: None,
                    {"threadId": str(uuid.uuid4()), "cwd": str(self.store.database_path.parent), "probe": True})
                try:
                    self._catalog(probe.control("initialize"))
                finally:
                    probe.close()
            if not self.catalog:
                raise CoordinationError("Claude Code did not advertise available models. Update Claude Code and try again.")
            return {"data": self.catalog}
        if method == "thread/start":
            thread_id = str(uuid.uuid4())
            options = self._options(params)
            # The new thread has no stored binding yet; use the prepared one.
            options["instructionRevision"] = params.get("instructionRevision")
            options["primaryAgent"] = params.get("primaryAgent")
            self._connection(thread_id, options)
            with self.store._connection() as db:
                db.execute("INSERT INTO claude_sessions (thread_id,native_id) VALUES (?,?)", (thread_id, thread_id))
            return {"thread": self._history(thread_id), "model": options["model"], "reasoningEffort": options["effort"]}
        if method == "thread/resume":
            # Opening saved history does not need authentication or a running CLI.
            self.options[thread_id] = self._options(params)
            return {"thread": self._history(thread_id, include_turns=not params.get("excludeTurns", False)), "model": self.options[thread_id]["model"],
                    "reasoningEffort": self.options[thread_id]["effort"]}
        if method == "thread/fork":
            return self._fork(thread_id, params)
        if method == "thread/read":
            return {"thread": self._history(thread_id, include_turns=params.get("includeTurns", True))}
        if method in {"thread/archive", "thread/unarchive", "thread/name/set"}:
            if method == "thread/archive":
                connection = self.connections.pop(thread_id, None)
                if connection:
                    connection.close()
                self.persistence.submit(lambda: claude_background.forget(self.store, thread_id), key=thread_id)
            return {}
        if method == "turn/steer":
            with self.lock:
                turn = self.turns.get(thread_id)
                if not turn or turn["id"] != params.get("expectedTurnId"):
                    raise CoordinationError("The active Claude turn changed or finished. Your message was not sent.")
                if turn.get("trigger", {}).get("kind") == "contextCompaction":
                    raise ProviderCommandRejected("Wait for compaction to finish before steering.")
                turn_id = turn["id"]
                connection = self.connections.get(thread_id)
                if not connection:
                    raise CoordinationError("Claude Code disconnected. Stop the turn and send again.")
                user = {"id": str(uuid.uuid4()), "type": "userMessage", "content": application_context.authored_parts(params["input"])}
                # Record before writing: the reader can deliver a result as
                # soon as stdin is flushed. Roll back a rejected write.
                turn["items"].append(user)
            try:
                self._send_user(connection, thread_id, {**user, "content": params["input"]})
            except Exception:
                with self.lock:
                    if user in turn["items"]:
                        turn["items"].remove(user)
                raise
            self._item(thread_id, user, completed=True)
            return {"turnId": turn_id}
        if method in {"turn/start", "thread/compact/start"}:
            if thread_id in self.turns:
                raise CoordinationError("A Claude turn is already running.")
            options = self._bound_options(thread_id, {**self.options.get(thread_id, {}), **self._options(params)})
            connection = self._connection(thread_id, options)
            user = {"id": params.get("_coordination_input_id") or str(uuid.uuid4()), "type": "userMessage", "content": application_context.authored_parts(params["input"])}
            with self.lock:
                turn = self.turns.get(thread_id)
                # A resumed process can start queued background-task work
                # before this prompt; the prompt then joins that turn.
                joined = turn is not None
                if joined and method == "thread/compact/start":
                    raise ProviderCommandRejected("Wait for the active turn to finish, or stop it before compacting.")
                if joined:
                    turn["items"].append(user)
                else:
                    turn = {"id": str(uuid.uuid4()), "items": [user], "status": "inProgress"}
                    if method == "thread/compact/start":
                        turn["trigger"] = {"kind": "contextCompaction"}
                    self.turns[thread_id] = turn
                    self.turn_events[turn["id"]] = threading.Event()
                    self.interrupted_turns.pop(thread_id, None)
                    self.blocks[thread_id] = {}
                    self.confirmed_blocks[thread_id] = set()
                    self._emit("turn/started", thread_id, turn=copy.deepcopy(turn))
            try:
                self._send_user(connection, thread_id, {**user, "content": params["input"]})
            except Exception:
                if joined:
                    # Publish a joined prompt only after Claude accepts it.
                    with self.lock:
                        if user in turn["items"]:
                            turn["items"].remove(user)
                else:
                    self._finish(thread_id, "failed", "Claude Code disconnected before accepting the message.")
                raise
            if joined:
                self._item(thread_id, user, completed=True)
            return {"turn": copy.deepcopy(turn)}
        if method == "turn/interrupt":
            with self.lock:
                turn = self.turns.get(thread_id)
                if not turn or turn["id"] != params["turnId"]:
                    raise CoordinationError("The active Claude turn changed or finished.")
                turn_id = turn["id"]
                connection = self.connections.get(thread_id)
                pending_approval = any(request[0] == thread_id for request in self.requests.values())
                turn_event = self.turn_events.setdefault(turn_id, threading.Event())
                self.interrupted_turns[thread_id] = turn_id
            settled = False
            if isinstance(connection, ClaudeConnection):
                deadline = time.monotonic() + 2.0
                if not pending_approval:
                    try:
                        connection.control("interrupt", timeout=2.0)
                    except CoordinationError:
                        pass
                else:
                    try:
                        connection.write({"type": "control_request", "request_id": str(uuid.uuid4()),
                                          "request": {"subtype": "interrupt"}})
                    except CoordinationError:
                        pass
                settled = turn_event.wait(timeout=max(0.0, deadline - time.monotonic()))
            if not settled:
                # Escalate to SIGTERM only if Claude did not flush its native turn boundary within 2.0s.
                self._finish(thread_id, "interrupted")
                with self.lock:
                    if self.connections.get(thread_id) is connection:
                        self.connections.pop(thread_id, None)
                if connection is not None:
                    connection.close()
            return {}
        raise CoordinationError(f"Claude does not support {method}.")

    def _send_user(self, connection, thread_id, user):
        content = []
        for part in user["content"]:
            if part["type"] == "text":
                content.append({"type": "text", "text": part["text"]})
            elif part["type"] == "image":
                header, data = part["url"].split(",", 1)
                content.append({"type": "image", "source": {"type": "base64", "media_type": header[5:].split(";")[0], "data": data}})
        connection.write({"type": "user", "session_id": usage_native_id(self.store, thread_id), "parent_tool_use_id": None,
                          "uuid": user["id"], "message": {"role": "user", "content": content}})

    def _item(self, thread_id, item, *, completed=False):
        turn = self.turns.get(thread_id)
        if not turn:
            return
        old = next((i for i in turn["items"] if i["id"] == item["id"]), None)
        if old is None:
            turn["items"].append(item)
        else:
            old.update(item)
        self._emit("item/completed" if completed else "item/started", thread_id, turnId=turn["id"], item=copy.deepcopy(item))

    @staticmethod
    def _block(block, item_id):
        kind = block.get("type")
        if kind == "text":
            return {"id": item_id, "type": "agentMessage", "text": block.get("text", "")}
        if kind in {"thinking", "redacted_thinking"}:
            return {"id": item_id, "type": "reasoning", "summary": [block.get("thinking", "")]}
        if kind == "tool_use":
            return {"id": block["id"], "type": "mcpToolCall", "tool": block["name"],
                    "arguments": block.get("input", {}), "status": "inProgress"}
        return None

    def _message(self, thread_id, message):
        with self.lock:
            turn_id = self.turns.get(thread_id, {}).get("id")
            try:
                self._handle_message(thread_id, message)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Claude event handling failed: thread=%s turn=%s frame=%s",
                    thread_id, turn_id, message.get("type"))
                raise

    def _persist_started(self, thread_id):
        with self.store._connection() as db:
            db.execute("UPDATE claude_sessions SET started = 1 WHERE thread_id = ?", (thread_id,))

    def _handle_message(self, thread_id, message):
        # Results can describe background work outside the visible turn.
        from .browser_persistence import capturing_writes
        if capturing_writes():
            self.persistence.submit(lambda: self.usage.capture(thread_id, message), key=thread_id, required=False)
        else:
            self.usage.capture(thread_id, message)
        kind = message.get("type")
        if kind == "disconnected" or kind == "system" and message.get("subtype") in {
                "background_tasks_changed", "task_notification", "task_updated"}:
            self._track_background(thread_id, message)
        if kind == "system" and not message.get("parent_tool_use_id") and message.get("permissionMode"):
            mode = message["permissionMode"]
            self.effective_permissions[thread_id] = "default" if mode == "manual" else mode
            self._emit("thread/permissions/updated", thread_id,
                       permissionMode=self.effective_permissions[thread_id])
        if kind == "control_request":
            self._permission(thread_id, message)
            return
        if kind == "control_cancel_request":
            request_id = f"claude:{thread_id}:{message['request_id']}"
            self.requests.pop(request_id, None)
            self._emit("serverRequest/resolved", thread_id, requestId=request_id)
            return
        if kind == "disconnected":
            self._finish(thread_id, "failed", message.get("error") or "Claude Code disconnected. Send again to resume.")
            return
        if message.get("parent_tool_use_id"):
            return  # Nested agent blocks must not overwrite root stream indices.
        turn = self.turns.get(thread_id)
        if not turn:
            turn = self._begin_native_continuation(thread_id, message)
            if not turn:
                return
        if kind == "system" and message.get("subtype") == "init":
            # Remember in memory too: a process replacement must resume even
            # when this idempotent write is still waiting for SQLite.
            self.started.add(thread_id)
            self.persistence.submit(lambda: self._persist_started(thread_id), key=thread_id)
        elif kind == "system" and message.get("subtype") == "compact_boundary":
            metadata = message.get("compact_metadata") or {}
            item = {"id": message.get("uuid") or turn["id"] + "-compaction", "type": "contextCompaction"}
            before, after = metadata.get("pre_tokens"), metadata.get("post_tokens")
            if type(before) is int and type(after) is int:
                item["detail"] = f"Context changed from {before:,} to {after:,} tokens."
            self._item(thread_id, item, completed=True)
        elif kind == "stream_event":
            event = message.get("event", {})
            index = event.get("index", 0)
            if event.get("type") == "message_start":
                self.blocks[thread_id] = {}
                self.confirmed_blocks[thread_id] = set()
                self.stream_messages[thread_id] = (event.get("message") or {}).get("id")
            elif event.get("type") == "content_block_start":
                # Message-scoped identities match live-journal replay, so a
                # restored turn does not duplicate blocks it already holds.
                message_id = self.stream_messages.get(thread_id)
                item_id = f"claude-{message_id}-{index}" if message_id else str(uuid.uuid4())
                item = self._block(event["content_block"], item_id)
                if item:
                    self.blocks[thread_id][index] = item
                    self._item(thread_id, item)
            elif event.get("type") == "content_block_delta":
                item = self.blocks.get(thread_id, {}).get(index)
                if item:
                    delta = event.get("delta", {})
                    if delta.get("type") == "text_delta":
                        item["text"] += delta.get("text", "")
                        self._emit("item/agentMessage/delta", thread_id, turnId=turn["id"], itemId=item["id"], delta=delta.get("text", ""))
                    elif delta.get("type") == "thinking_delta":
                        item["summary"][0] += delta.get("thinking", "")
                        self._item(thread_id, item)
            elif event.get("type") == "content_block_stop":
                item = self.blocks.get(thread_id, {}).get(index)
                if item:
                    self._item(thread_id, item, completed=True)
        elif kind == "assistant":
            # Claude can emit one assistant frame per block, so its content
            # index is not the stream's index (e.g. thinking, then text, then a
            # tool). Reconcile by block kind/identity without duplicating text.
            confirmed = self.confirmed_blocks.setdefault(thread_id, set())
            for block in message.get("message", {}).get("content", []):
                item = self._block(block, str(uuid.uuid4()))
                if item:
                    candidates = [i for i in self.blocks.get(thread_id, {}).values() if i["type"] == item["type"]]
                    previous = next((i for i in candidates if i["id"] not in confirmed), None)
                    if previous is None and item["type"] == "agentMessage":
                        previous = next((i for i in candidates if i.get("text") == item["text"]), None)
                    if previous and item["type"] != "mcpToolCall":
                        item["id"] = previous["id"]
                    confirmed.add(item["id"])
                    self._item(thread_id, item, completed=True)
        elif kind == "user":
            content = message.get("message", {}).get("content", [])
            for block in content if isinstance(content, list) else []:
                if block.get("type") == "tool_result":
                    item = next((i for i in turn["items"] if i["id"] == block.get("tool_use_id")), None)
                    if item:
                        self._item(thread_id, {**item, "result": block.get("content"),
                            "status": "failed" if block.get("is_error") else "completed"}, completed=True)
        elif kind == "result":
            # A resumed CLI can finish queued background notifications before
            # answering our new prompt. Match the consumed input UUIDs, not
            # merely the session: otherwise an empty notification result ends
            # the visible turn and all subsequent research/output is dropped.
            # Only a result consuming the latest submitted instruction can
            # complete the visible turn. Earlier results may precede another
            # Claude response when stdin arrived near a turn boundary.
            prompt_id = next((i["id"] for i in reversed(turn["items"]) if i.get("type") == "userMessage"),
                             None if "trigger" in turn else turn["items"][0]["id"])
            prompt_ids = message.get("user_message_uuids") or []
            prompt_ids = [*prompt_ids, message.get("user_message_uuid")]
            if prompt_id is None:
                pass  # A native continuation has no Ribbon Field prompt; its own result ends it.
            elif any(prompt_ids):
                if prompt_id not in prompt_ids:
                    return
            elif (message.get("origin") or {}).get("kind") in {"task-notification", "auto-continuation"} or message.get("resume_reason"):
                return
            # Older CLIs and startup failures can omit attribution entirely.
            if self.interrupted_turns.get(thread_id) == turn["id"]:
                self._finish(thread_id, "interrupted")
                return
            failed = message.get("is_error") or message.get("subtype") != "success"
            error = "\n".join(message.get("errors") or []) or message.get("result") if failed else None
            if turn.get("trigger", {}).get("kind") == "contextCompaction" and not any(
                    item["type"] == "contextCompaction" for item in turn["items"]):
                # Claude can settle the local command with only its diagnostic,
                # e.g. "Not enough messages to compact." No boundary was installed.
                detail = next((item["text"] for item in reversed(turn["items"])
                               if item["type"] == "agentMessage" and item.get("text")), None)
                self._item(thread_id, {"id": turn["id"] + "-compaction", "type": "contextCompaction",
                                       "detail": detail or error or "Claude returned without a compaction boundary."},
                           completed=True)
            self._finish(thread_id, "failed" if failed else "completed", error)

    def _begin_native_continuation(self, thread_id, message):
        """Open a turn for work Claude starts on its own while idle.

        A kept-alive Claude Code process wakes when a background task or
        subagent finishes (``<task-notification>``) and continues the session
        without any Ribbon Field prompt. Its output must become a real turn:
        otherwise it is never committed, its completion summary goes stale, and
        its frames remain in the live journal. Only the start of a top-level
        model response opens such a turn; task progress and results do not.
        """
        kind = message.get("type")
        if kind == "system" and message.get("subtype") == "task_notification":
            self.idle_triggers[thread_id] = {
                "kind": "taskNotification",
                "taskId": message.get("task_id"),
                "status": message.get("status"),
                "summary": " ".join(str(message.get("summary") or "")[:1000].split())[:480] or None,
            }
            return None
        starts = (kind == "assistant"
                  or kind == "stream_event" and (message.get("event") or {}).get("type") == "message_start")
        if not starts or self.closed or thread_id not in self.connections:
            return None
        turn = {"id": str(uuid.uuid4()), "items": [], "status": "inProgress",
                "trigger": self.idle_triggers.pop(thread_id, None) or {"kind": "nativeContinuation"}}
        self.turns[thread_id] = turn
        self.turn_events[turn["id"]] = threading.Event()
        self.interrupted_turns.pop(thread_id, None)
        self.blocks[thread_id] = {}
        self.confirmed_blocks[thread_id] = set()
        self._emit("turn/started", thread_id, turn=copy.deepcopy(turn))
        return turn

    def _finish(self, thread_id, status, error=None):
        with self.lock:
            self._complete_turn(thread_id, status, error)

    def _complete_turn(self, thread_id, status, error=None):
        turn = self.turns.pop(thread_id, None)
        if not turn:
            return
        self.interrupted_turns.pop(thread_id, None)
        turn_event = self.turn_events.pop(turn["id"], None)
        if turn_event is not None:
            turn_event.set()
        turn["status"] = status
        for item in turn["items"]:
            if item.get("status") == "inProgress":
                item["status"] = "completed" if status == "completed" else status
        if error:
            turn["error"] = {"message": str(error)}
        # A read can reconcile before the completion callback reaches the
        # browser mirror. Retain its terminal outcome independently of disk.
        self.completed[thread_id] = copy.deepcopy(turn)
        self.requests = {k: v for k, v in self.requests.items() if v[0] != thread_id}
        self.blocks.pop(thread_id, None)
        self.confirmed_blocks.pop(thread_id, None)
        self.idle_triggers.pop(thread_id, None)
        self.stream_messages.pop(thread_id, None)
        self._emit("turn/completed", thread_id, turn=copy.deepcopy(turn))

    def _refuses_unattended(self, thread_id, request):
        """Whether to refuse a retained confirmation that nobody will answer.

        Claude never auto-allows these commands. A thread created by another
        agent, or a fresh unattended schedule or external assignment, has
        nobody at its approval controls, so waiting only stalls the turn. Ask rules,
        hooks, questions and other conversations keep their pending request,
        as does one whose origin cannot be read.
        """
        mode = self.effective_permissions.get(thread_id) or self.options.get(thread_id, {}).get("permission_mode")
        reason, category = request.get("decision_reason"), request.get("decision_reason_type")
        if mode != "bypassPermissions" or request.get("tool_name") != "Bash" or not reason:
            return False
        # A compound command wraps the reason of one part, which can be a rule.
        if category != "safetyCheck" and not (
                category == "subcommandResults" and DANGEROUS_REMOVAL.match(reason)):
            return False
        try:
            with self.store.reading(), self.store._connection() as db:
                if thread_id in app_agent_creators(db, thread_id) or unattended_scheduled_thread(db, thread_id):
                    return True
                # Direct external assignments create a new conversation. A role
                # route can reuse an attended one. Limit refusal to the assigned
                # turn itself, and preserve approvals after any human steering.
                turn_id = self.turns.get(thread_id, {}).get("id")
                return bool(db.execute("""SELECT 1 FROM external_work
                    WHERE thread_id=:thread AND turn_id=:turn AND state='running' AND route_json IS NULL
                    AND NOT EXISTS (SELECT 1 FROM turn_notification_context
                        WHERE thread_id=:thread AND origin='user')""",
                    {"thread": thread_id, "turn": turn_id}).fetchone())
        except (sqlite3.Error, CoordinationError):
            logging.getLogger(__name__).exception("Cannot read the origin of Claude thread %s", thread_id)
            return False

    def _permission(self, thread_id, message):
        request, request_id = message["request"], message["request_id"]
        connection = self.connections.get(thread_id)
        if not connection:
            return
        if request.get("subtype") != "can_use_tool":
            connection.write({"type": "control_response", "response": {"subtype": "error", "request_id": request_id,
                "error": "This Claude control request is not supported by Ribbon Field."}})
            return
        # Claude retains some native confirmations even in bypassPermissions.
        # Show its explanation instead of only the tool's action description.
        reason = request.get("decision_reason")
        if self._refuses_unattended(thread_id, request):
            logging.getLogger(__name__).warning(
                "Refused an unattended Claude safety confirmation: thread=%s tool_use=%s reason=%s",
                thread_id, request.get("tool_use_id"), reason)
            connection.write({"type": "control_response", "response": {
                "subtype": "success", "request_id": request_id, "response": {
                    "behavior": "deny", "interrupt": False,
                    "message": UNATTENDED_REFUSAL.format(reason=str(reason).rstrip("."))}}})
            return
        key = f"claude:{thread_id}:{request_id}"
        self.requests[key] = (thread_id, request_id, request)
        params = {"threadId": thread_id, "turnId": self.turns.get(thread_id, {}).get("id")}
        if request.get("tool_name") == "AskUserQuestion":
            method = "item/tool/requestUserInput"
            params["questions"] = [{**q, "id": str(i)} for i, q in enumerate(request.get("input", {}).get("questions", []))]
        else:
            method = "item/commandExecution/requestApproval"
            params.update(reason=reason or request.get("description") or request.get("tool_name"),
                          command=json.dumps(request.get("input", {}), indent=2), availableDecisions=["accept", "decline", "cancel"])
        self.on_event({"id": key, "method": method, "params": params})

    def write(self, message, *, answer_key=None):
        pending = self.requests.get(message.get("id"))
        if not pending:
            raise CoordinationError("This Claude request is no longer pending.")
        thread_id, request_id, request = pending
        result = message.get("result", {})
        if request.get("tool_name") == "AskUserQuestion" and "answers" in result:
            answers = {q["question"]: ", ".join(result["answers"][str(i)]["answers"])
                       for i, q in enumerate(request["input"]["questions"])}
            response = {"behavior": "allow", "updatedInput": {**request["input"], "answers": answers}}
        elif result.get("decision") == "accept":
            response = {"behavior": "allow", "updatedInput": request.get("input", {})}
        else:
            response = {"behavior": "deny", "message": "The user declined this request.", "interrupt": result.get("decision") == "cancel"}
        frame = {"type": "control_response", "response": {
            "subtype": "success", "request_id": request_id, "response": response}}
        if answer_key is not None:
            self.connections[thread_id].write(frame, answer_key=answer_key)
        else:
            self.connections[thread_id].write(frame)
            self.requests.pop(message["id"], None)

    def close(self):
        self.closed = True
        for thread_id, connection in list(self.connections.items()):
            connection.close()
            projection = getattr(self.store, "provider_projection", None)
            if projection is None or not getattr(projection.sessions, "transport_handover", False):
                self._finish(thread_id, "interrupted")
        self.connections.clear()
        self.persistence.close()
