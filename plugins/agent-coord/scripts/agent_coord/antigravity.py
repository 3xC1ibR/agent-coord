"""Google Antigravity ACP transport and Ribbon Field conversation adapter.

Uses the official ACP runtime, not the Antigravity IDE or Gemini CLI. Protocol
behavior follows T3 Code's Antigravity adapter and the ACP v1 specification.
"""
from __future__ import annotations

from . import application_context
from .history_persistence import read_history

import copy
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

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
from .antigravity_setup import (
    config_model_values,
    current_model,
    model_catalog,
    provider_directory,
    resolve_runtime,
    server_signed_in,
    supports_native_compaction,
    supports_steering,
)
from . import antigravity_checkpoints, antigravity_compaction_settings
from .claude_progress import read_process_table, tool_cpu_times
from .antigravity_skills import SkillContext, prepare_skills, refresh_notice
from .provider_retention import RETIREMENT_FIELDS, retired_native, retired_session_notice
from .native_prompt import NativePromptState
from .context import client_environment, cli_path, coordination_bootstrap
from . import instruction_bindings
from .conversation_sync import ConversationSync
from .message_delivery import MessageDelivery
from .provider_notices import notice_prefix, turn_notice
from .provider_transport import ProviderCommandRejected
from .store import CoordinationError
from .permission_modes import acp_modes, acp_current_mode, legacy_mode, validate_mode

AUTH_PREFIX = "Open the following link to authenticate the ACP server: "
BROWSER_MARKER = "RIBBON_FIELD_AUTH_URL="
SIGN_IN = "Sign in to Antigravity with agent-coord antigravity login on this machine, then try again."
# agy has no automatic compaction setting. Long sessions otherwise grow toward
# the model's 1M-2M window, and every turn re-reads that context from quota.
# The user sets the threshold in Settings; antigravity_compaction_settings
# stores it and owns the default (750,000 tokens) and the environment override.
DEFAULT_ANTIGRAVITY_AUTO_COMPACT_TOKENS = antigravity_compaction_settings.DEFAULT_TOKENS
AUTO_COMPACT_ENVIRONMENT = antigravity_compaction_settings.ENVIRONMENT


def auto_compact_threshold(store=None):
    """Context tokens that trigger automatic compaction after a turn; 0 disables it.

    An explicitly set environment variable wins; otherwise the saved setting in
    the store applies, read live so a saved change needs no restart.
    """
    return antigravity_compaction_settings.threshold(store)
EXECUTION_ERROR_PREFIX = "Agent execution error: "
EXECUTION_ERROR_GUIDANCE = (
    "\n\nRibbon Field reset the Antigravity connection. Send a message to continue in the same "
    "conversation; review saved tool outcomes before repeating any actions.")
# How long a signed-in standalone server stands in for a signed-out agy CLI.
CLI_SIGN_IN_RETRY_SECONDS = 600
STEER_CHANGED = "The active Antigravity turn changed or finished. Your message was not sent."
# The standalone server reports "antigravity-acp"; agy acp reports "Antigravity ACP Server".
SERVER_AGENT, CLI_AGENT = "antigravity-acp", "antigravity acp server"
AGENT_NAMES = {SERVER_AGENT, CLI_AGENT}
YOLO_MODE = {"id": "yolo", "label": "Dangerously skip permissions",
             "description": "Start agy acp with --dangerously-skip-permissions; Antigravity approves every tool request."}
# Mode identifiers renamed between ACP 1.3.0 and agy acp 1.5.
MODE_ALIASES = {"auto_edit": "accept-edits", "accept-edits": "auto_edit"}


def _background_command_count(items):
    """ACP 1.5 can stream a reply before sending the command's terminal update."""
    commands = 0
    after_reply = False
    for item in reversed(items):
        if item.get("type") == "agentMessage":
            after_reply = True
        elif item.get("type") == "mcpToolCall" and item.get("status") == "inProgress":
            if item.get("providerToolName") != "run_command" or not (after_reply or item.get("backgroundTaskId")):
                return 0  # A foreground tool still owns the activity indicator.
            commands += 1
    return commands if after_reply else 0


def _background_task_receipt(result):
    if isinstance(result, dict):
        if "exit_code" in result:
            return None
        result = result.get("output")
    if isinstance(result, list):
        texts = (part.get("content", {}) for part in result if isinstance(part, dict))
        result = next((part.get("text") for part in texts if isinstance(part, dict) and part.get("type") == "text"), None)
    if isinstance(result, str):
        marker = re.match(r"^Tool is running as a background task with task id:\s*([\w./-]+)", result)
        if marker:
            return marker[1]
    return None


def _collapse_repeated_detail(detail: str) -> str:
    """Return ``a`` when ACP 1.3.0 wraps an error with itself as ``a: a``."""
    detail = detail.strip()
    half, remainder = divmod(len(detail) - 2, 2)
    if half > 0 and not remainder and detail[half:half + 2] == ": " and detail[:half] == detail[half + 2:]:
        return detail[:half]
    return detail


class _ProcessScratchDirectory:
    """Scratch directory for an ACP process that survives coordinator handover."""

    def __init__(self, path: Path, store):
        self.path = Path(path)
        self.name = str(self.path)
        self.store = store

    def cleanup(self) -> None:
        if not transport_handover_active(self.store):
            shutil.rmtree(self.path, ignore_errors=True)


@contextmanager
def _edit_profile_config(path):
    """Merge owned fields under a per-file lock and publish changes atomically."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (path.parent / f".agent-coord-{path.stem}.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        original = path.read_bytes() if path.exists() else None
        try:
            config = json.loads(original) if original is not None else {}
        except ValueError as exc:
            raise CoordinationError(f"Cannot parse Antigravity {path.stem} at {path}. Repair that JSON before starting.") from exc
        if not isinstance(config, dict):
            raise CoordinationError(f"Antigravity {path.stem} must be a JSON object: {path}")
        before = copy.deepcopy(config)
        yield config
        if config == before:
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(json.dumps(config, indent=2) + "\n")
            if (path.read_bytes() if path.exists() else None) != original:
                raise CoordinationError(f"Antigravity {path.stem} changed during setup. Try again.")
            os.replace(temporary, path)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)


def ensure_coordination_hooks(profile):
    """Install only our entry in the ACP private profile; preserve user hooks."""
    from .hook import ANTIGRAVITY_WRITE_TOOLS

    hook = cli_path().with_name("agent-coord-hook")
    if not hook.is_file():
        raise CoordinationError(f"Antigravity coordination hook is missing: {hook}. Reinstall or rebuild Ribbon Field.")
    path = profile / "config/hooks.json"
    with _edit_profile_config(path) as config:
        config["ribbon-field-coordination"] = {"PreToolUse": [{
            "matcher": "|".join(sorted(ANTIGRAVITY_WRITE_TOOLS | {"schedule"})),
            "hooks": [{"type": "command", "timeout": 10,
                "command": shlex.join(["env", "AGENT_COORD_CLIENT=antigravity", sys.executable, str(hook)])}],
        }]}
    return path


class AntigravityConnection(ACPConnection):
    label = "Antigravity"
    sign_in = SIGN_IN

    def __init__(self, store, callback, options, *, command=None):
        self.callback, self.options = callback, options
        self.auth_urls = set()
        self.on_auth_failure = options.get("on_auth_failure")
        root = provider_directory(store)
        profile = root / "profile"
        acp = profile / "antigravity-acp"
        acp.mkdir(parents=True, exist_ok=True, mode=0o700)
        profile.chmod(0o700)
        if options.get("threadId"):
            ensure_coordination_hooks(profile)
        acp.chmod(0o700)
        settings_path = acp / "settings.json"
        with _edit_profile_config(settings_path) as settings:
            auth = settings.setdefault("auth", {})
            if not isinstance(auth, dict):
                raise CoordinationError(f"Antigravity auth must be a JSON object in {settings_path}")
            auth["type"] = "oauth-personal"
        skip_permissions = options.get("permission_mode") == "yolo"
        if command is None:
            runtime = options.get("runtime") or resolve_runtime(store)
            command = runtime.command(profile, skip_permissions=skip_permissions)
            if options.get("primaryAgent"):
                if runtime.kind != "cli":
                    raise CoordinationError("This thread's primary agent needs the agy command-line runtime. "
                                            "Sign in to agy, then reopen the thread.")
                # agy fixes the agent when it creates the session; resumes keep it.
                command += ["--agent", options["primaryAgent"]]
            harness = runtime.harness
            self.runtime_identity = runtime.identity
            self.skips_permissions = runtime.kind == "cli" and skip_permissions
        else:
            # Explicit commands are tests and diagnostics; they never retire.
            harness = Path(command[0]).with_name("localharness_external")
            self.runtime_identity = None
            self.skips_permissions = "--dangerously-skip-permissions" in command
        self.agent_name = self.agent_version = None
        removed = {"GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
                   "GOOGLE_CLOUD_LOCATION", "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_GENAI_USE_VERTEXAI",
                   "GCLOUD_PROJECT", "CLOUDSDK_CORE_PROJECT", "AGY_ACP_CCPA_PROJECT", "AGY_ACP_ENABLE_OAUTH",
                   "GEMINI_HOME", "BROWSER", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "AGENT_COORD_DELEGATION_ID",
                   "AGENT_COORD_ZELLIJ_WAKE"}
        env = {k: v for k, v in os.environ.items() if k.upper() not in removed and not k.startswith("ZELLIJ")}
        env = client_environment(env, store.database_path, "antigravity", session_id=options.get("threadId"))
        # Capture browser requests on both stdout and stderr. Model discovery
        # must never open a browser or start an implicit login.
        helper = 'print("' + BROWSER_MARKER + '"+__import__("sys").argv[1],file=__import__("sys").stderr)'
        # GEMINI_HOME, file token storage and the harness path configure the
        # standalone server, which keeps its own token in the profile. agy acp
        # receives the profile through --gemini-dir and uses the agy CLI login
        # in the login Keychain, so an installed, signed-in agy needs no
        # separate Ribbon Field sign-in.
        env.update(GEMINI_HOME=str(profile), AGY_ACP_FORCE_FILE_STORAGE="1",
                   PYTHONUNBUFFERED="1", BROWSER=shlex.join([sys.executable, "-c", helper]) + " %s")
        env.pop("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", None)
        if harness is not None:
            env["ANTIGRAVITY_HARNESS_PATH"] = str(harness)
        scratch_path = Path(tempfile.mkdtemp(prefix="process-", dir=root))
        self.temporary = _ProcessScratchDirectory(scratch_path, store)
        env.update({key: self.temporary.name for key in ("TMPDIR", "TMP", "TEMP")})
        try:
            super().__init__(
                callback,
                command=command,
                cwd=options["cwd"],
                env=env,
                store=store,
                provider="antigravity",
                thread_id=options.get("threadId"),
            )
        except Exception:
            shutil.rmtree(scratch_path, ignore_errors=True)
            raise

    def _init_attached(self, *, options=None, on_auth_failure=None, scratch_dir=None, runtime=None, **kwargs):
        self.options = dict(options or {})
        self.auth_urls = set()
        self.on_auth_failure = on_auth_failure
        # A process saved by an earlier backend has an unrecorded runtime. It
        # keeps serving its active turn and is replaced when idle. A recorded
        # identity of None is an explicit command and is never replaced.
        self.runtime_identity = "unrecorded" if runtime is None else runtime.get("identity")
        runtime = runtime or {}
        self.agent_name = runtime.get("agent_name")
        self.agent_version = runtime.get("agent_version")
        self.skips_permissions = bool(runtime.get("skips_permissions"))
        self.temporary = (
            _ProcessScratchDirectory(Path(scratch_dir), self.store)
            if scratch_dir
            else None
        )

    def initialize(self):
        result = self.request("initialize", {"protocolVersion": 1,
            "clientInfo": {"name": "ribbon-field", "version": "1.0"},
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}})
        # Google's 1.x runtime reports version 2 with the legacy ACP shape.
        agent = result.get("agentInfo") or {}
        if (result.get("protocolVersion") not in (1, 2) or "agentCapabilities" not in result
                or str(agent.get("name", "")).strip().lower() not in AGENT_NAMES):
            raise CoordinationError("Unsupported Antigravity ACP protocol. Update the runtime and Ribbon Field.")
        self.capabilities = result["agentCapabilities"]
        self.agent_name = agent.get("name")
        self.agent_version = agent.get("version")
        return result

    def runtime_state(self):
        return {"identity": self.runtime_identity, "agent_name": self.agent_name,
                "agent_version": self.agent_version, "skips_permissions": self.skips_permissions}


    def _authorization(self, line):
        prefix = next((p for p in (AUTH_PREFIX, BROWSER_MARKER) if line.startswith(p)), None)
        if prefix is None:
            return False
        url = line[len(prefix):].strip()
        parsed = urlparse(url)
        if len(url) > 16384 or parsed.scheme != "https" or parsed.netloc != "accounts.google.com" or any(c.isspace() for c in url):
            error = CoordinationError("Antigravity returned an invalid Google sign-in URL.")
            self._fail(error)
            if self.on_auth_failure is not None:
                self.on_auth_failure(error)
        elif not self.options.get("authorize"):
            error = CoordinationError(SIGN_IN)
            self._fail(error)
            if self.on_auth_failure is not None:
                self.on_auth_failure(error)
        elif url not in self.auth_urls:
            self.auth_urls.add(url)
            self.options["authorize"](url)
        return True

    def _consume_line(self, line):
        return self._authorization(line)

    def close(self):
        projection = getattr(self.store, "provider_projection", None)
        native = getattr(self, "native_session_id", None)
        if (projection is not None and projection is self.process_owner and native and not transport_handover_active(self.store)
                and self.agent_name and self.agent_name.lower() == CLI_AGENT):
            # A retained transport can predate orderly stdin shutdown. Let agy
            # release its own command PTYs before the owner signals the host.
            # A close may originate on the projection reader itself.
            with self.lock:
                if self.closed or getattr(self, "_retiring", False):
                    return
                self._retiring = True
            try:
                receipt = self.submit("session/close", {"sessionId": native})
            except (CoordinationError, RuntimeError, OSError):
                self._close_transport()
                return
            timeout = threading.Timer(3, self._close_transport)
            timeout.daemon = True
            def released(_):
                timeout.cancel()
                self._close_transport()
            receipt.add_done_callback(released)
            timeout.start()
            return
        self._close_transport()

    def _close_transport(self):
        with self.lock:
            if getattr(self, "_transport_retired", False):
                return
            self._transport_retired = True
        try:
            super().close()
        finally:
            preserving = getattr(getattr(self.process_owner, "sessions", None), "transport_handover", False)
            if self.temporary is not None and not preserving:
                self.temporary.cleanup()


def authenticate(connection, *, explicit=False):
    """Authenticate the standalone server; agy acp only on explicit sign-in.

    agy acp loads the agy CLI login by itself. Its oauth-personal method always
    opens a browser through the system opener (not BROWSER), so routine
    connections and catalog probes must not call it. A missing login then
    fails the session request with -32000, which reports the sign-in step.
    """
    name = str(getattr(connection, "agent_name", None) or "").strip().lower()
    if name == CLI_AGENT and not explicit:
        return {}
    return connection.request("authenticate", {"methodId": "oauth-personal"}, **({"timeout": 300} if explicit else {}))


def steerable(connection):
    """agy acp 1.5+ steers a running prompt. The standalone 1.5.2 server
    fails the second prompt ("Concurrent ...") instead, so it never steers."""
    name = str(getattr(connection, "agent_name", None) or "").strip().lower()
    return name == CLI_AGENT and supports_steering(getattr(connection, "agent_version", None))


def _runs_commands(connection):
    """Whether a command may still run under this process.

    agy ends its commands when it closes. An unreadable process table does not
    show that none is running. The standalone server always runs its harness as
    a child, so it is never reported free of commands.
    """
    pid = getattr(connection.process, "pid", None)
    if pid is None:
        return False
    commands = tool_cpu_times(read_process_table({pid}), pid)
    return commands is None or bool(commands)


def _holds_scratch_files(connection):
    """Whether the agent left a non-empty file in the process's TMPDIR."""
    scratch = getattr(connection, "temporary", None)
    if scratch is None:
        return False
    try:
        return any(os.lstat(os.path.join(directory, name)).st_size
                   for directory, _, names in os.walk(scratch.name) for name in names)
    except OSError:
        return True


def _saved_state(row):
    """The saved options of an antigravity_sessions row; empty when absent or unreadable."""
    try:
        value = json.loads(row["options_json"]) if row is not None and row["options_json"] else {}
    except (ValueError, TypeError, IndexError, KeyError):
        return {}
    return value if isinstance(value, dict) else {}


class AntigravityRPC:
    def __init__(self, store, on_event, *, connection_factory=AntigravityConnection):
        self.store, self.on_event, self.connection_factory = store, on_event, connection_factory
        self.connections, self.options, self.turns, self.requests, self.native = {}, {}, {}, {}, {}
        self.completed = {}
        self.resolved_models = {}
        self.pending_bindings = {}
        self.append_texts = {}
        self.catalog = None
        self.permission_catalogs = {}
        self.effective_permissions = {}
        self.closed = False
        self.lock = threading.RLock()
        self.catalog_lock = threading.Lock()
        self.cli_signed_out_at = None
        self.delivery = MessageDelivery(store)
        self.conversation_sync = ConversationSync()
        self.delivery_turns = {}
        self.last_activity = {}
        self.prompt_locks = {}
        self.skill_contexts = {}
        # Threads whose native session storage retention retired, mapped to the
        # retirement time; their next turn starts a new native session.
        self.retired_sessions = {}
        self.active_request_ids = {}
        # Latest context occupancy per thread, and automatic compaction state:
        # attempted (until the next ordinary turn starts), before (occupancy
        # when it started), measure (read the next occupancy as the result),
        # floor (an ineffective or failed attempt; wait for growth past it).
        self.context_used = {}
        self.auto_compaction = {}
        # Wall-clock start of each compaction turn, to match its native checkpoint.
        self.compaction_started = {}
        # Brain directories holding native transcripts (tests substitute their own).
        self.brain_roots = antigravity_checkpoints.brain_roots(provider_directory(store) / "profile")
        self.prompt_futures = {}
        self.turn_events = {}
        self._replay_collectors = {}
        # Turns a backend update is stopping; their late requests are refused.
        self.update_stopping = set()
        # Prompt responses superseded by steering, kept for steering rollback.
        self.superseded_outcomes = {}
        self.catalog_from_models = False
        # A retained ACP process skips AntigravityConnection.__init__ on handover.
        profile = provider_directory(store) / "profile"
        if profile.is_dir():
            try:
                ensure_coordination_hooks(profile)
            except (OSError, CoordinationError) as exc:
                logging.getLogger(__name__).warning("Could not refresh Antigravity coordination hooks: %s", exc)
        with store._connection() as db:
            self.initial_prompt = NativePromptState(store, "antigravity", db)
            db.execute("CREATE TABLE IF NOT EXISTS antigravity_sessions (thread_id TEXT PRIMARY KEY, native_id TEXT NOT NULL)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(antigravity_sessions)")}
            for column in ("channel", "native_session_id", "turn_id", "request_id", "options_json", "pending_approvals_json"):
                if column not in columns:
                    db.execute(f"ALTER TABLE antigravity_sessions ADD COLUMN {column} TEXT")

    def _emit(self, method, thread_id, **params):
        self.on_event({"method": method, "params": {"threadId": thread_id, **params}})

    def _auth_failed(self, thread_id, error):
        if not thread_id:
            return
        self._finish(
            thread_id,
            "failed",
            str(error),
            termination={"origin": "runtime", "reason": "authorization_required", "execution": "unknown"},
        )

    def _persist_session_state(self, thread_id: str) -> None:
        with self.lock:
            native_id = self.native.get(thread_id)
            if not native_id:
                return
            connection = self.connections.get(thread_id)
            channel = getattr(connection, "channel", None)
            scratch_dir = getattr(getattr(connection, "temporary", None), "name", None)
            turn = self.turns.get(thread_id)
            turn_id = turn["id"] if turn else None
            request_id = self.active_request_ids.get(thread_id) if turn_id else None
            options_data = {
                **(self.options.get(thread_id) or {}),
                "_resolved_model": self.resolved_models.get(thread_id),
                "_effective_permission": self.effective_permissions.get(thread_id),
                "_scratch_dir": scratch_dir,
                "_runtime": connection.runtime_state() if hasattr(connection, "runtime_state") else None,
            }
            skills = self.skill_contexts.get(thread_id)
            if skills is not None:
                # Retention keeps the snapshots a retained conversation was given.
                options_data["_skill_context"] = skills.record()
            observed_compaction = self._observed_compaction(thread_id)
            if observed_compaction is not None:
                # Only an advertised capability is saved; the version fallback is recomputed.
                options_data["_supports_compaction"] = observed_compaction
            approvals_data = {
                key: {"request_id": req_id, "request": req}
                for key, (tid, req_id, req) in self.requests.items()
                if tid == thread_id
            }
        options_json = json.dumps(options_data, sort_keys=True)
        approvals_json = json.dumps(approvals_data, sort_keys=True)

        def write_row():
            with self.store.database_operation("antigravity.session_state"), self.store._connection() as db:
                db.execute(
                    """INSERT INTO antigravity_sessions (
                        thread_id, native_id, channel, native_session_id,
                        turn_id, request_id, options_json, pending_approvals_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        native_id = excluded.native_id,
                        channel = excluded.channel,
                        native_session_id = excluded.native_session_id,
                        turn_id = excluded.turn_id,
                        request_id = excluded.request_id,
                        options_json = excluded.options_json,
                        pending_approvals_json = excluded.pending_approvals_json""",
                    (thread_id, native_id, channel, native_id, turn_id, request_id, options_json, approvals_json),
                )

        run_or_capture_write(write_row, required=True)

    @classmethod
    def _approval_display(cls, thread_id: str, turn_id: str | None, request: dict) -> tuple[str, dict]:
        tool = request.get("toolCall", {})
        options = [o for o in request.get("options", []) if isinstance(o.get("optionId"), str) and o["optionId"]]
        question = str(tool.get("toolCallId", "")).startswith("interaction_")
        params: dict = {"threadId": thread_id, "turnId": turn_id}
        if question and options:
            method = "item/tool/requestUserInput"
            params["questions"] = [{
                "id": tool["toolCallId"],
                "question": tool.get("title", "Choose an option"),
                "allowCustomAnswer": False,
                "options": [{"value": o["optionId"], "label": o.get("name", o["optionId"])} for o in options],
            }]
        else:
            method = "item/commandExecution/requestApproval"
            decisions = {"allow_once": "accept", "allow_always": "acceptForSession", "reject_once": "decline"}
            params.update(
                reason=tool.get("title", "Antigravity tool request"),
                command=json.dumps(cls._bounded(tool.get("rawInput", tool.get("content", {}))), indent=2),
                availableDecisions=(
                    [decisions[o["kind"]] for o in options if o.get("kind") in decisions]
                    if not question
                    else []
                ) + ["cancel"],
            )
        return method, params

    def attach_channel(self, thread_id, channel, pid, *, returncode=None):
        """Rebind a surviving Antigravity ACP channel during CoordinatorProjection.load()."""
        projection = getattr(self.store, "provider_projection", None)
        if not thread_id:
            attached = self.connection_factory.attach(
                self.store, lambda _: None, None, channel, pid, provider="antigravity", returncode=returncode
            )
            if returncode is None and projection is not None:
                projection.close_channel(channel)
            return attached

        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT * FROM antigravity_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
            prompt_row = None
            if row is not None:
                native_id = row["native_session_id"] or row["native_id"]
                prompt_row = db.execute(
                    "SELECT started FROM native_prompt_initialization WHERE provider='antigravity' AND thread_id=? AND native_id=?",
                    (thread_id, native_id),
                ).fetchone()
                browser_row = (
                    db.execute("SELECT cwd, model, permission_mode, yolo FROM browser_sessions WHERE thread_id=?", (thread_id,)).fetchone()
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='browser_sessions'").fetchone()
                    else None
                )
        if row is None:
            attached = self.connection_factory.attach(
                self.store, lambda _: None, thread_id, channel, pid, provider="antigravity", returncode=returncode
            )
            if returncode is None and projection is not None:
                projection.close_channel(channel)
            return attached

        native_id = row["native_session_id"] or row["native_id"]
        saved_options = json.loads(row["options_json"]) if row["options_json"] else {}
        resolved_model = saved_options.pop("_resolved_model", None)
        effective_permission = saved_options.pop("_effective_permission", None)
        scratch_dir = saved_options.pop("_scratch_dir", None)
        runtime_state = saved_options.pop("_runtime", None)
        saved_compaction = saved_options.pop("_supports_compaction", None)
        saved_skills = SkillContext.from_record(saved_options.pop("_skill_context", None))
        for key in RETIREMENT_FIELDS:
            saved_options.pop(key, None)
        if not saved_options and browser_row is not None:
            mode = browser_row["permission_mode"] or legacy_mode("antigravity", bool(browser_row["yolo"]))
            saved_options = {
                "cwd": browser_row["cwd"],
                "model": browser_row["model"],
                "permission_mode": mode,
                "yolo": mode == "yolo",
            }
        active_turn_id = row["turn_id"]
        active_request_id = row["request_id"]
        approvals = json.loads(row["pending_approvals_json"]) if row["pending_approvals_json"] else {}
        saved_history = read_history(self.store, thread_id) if active_turn_id else None

        connection = None

        def on_message(message):
            if connection is not None and self.connections.get(thread_id) is connection:
                self._message(thread_id, message)

        connection = self.connection_factory.attach(
            self.store,
            on_message,
            thread_id,
            channel,
            pid,
            provider="antigravity",
            returncode=returncode,
            options=saved_options,
            on_auth_failure=lambda error: self._auth_failed(thread_id, error),
            scratch_dir=scratch_dir,
            runtime=runtime_state,
        )
        # The retained process does not repeat its command catalog after a handover.
        connection.retained_compaction = saved_compaction if isinstance(saved_compaction, bool) else None

        with self.lock:
            connection.native_session_id = native_id
            self.connections[thread_id] = connection
            self.native[thread_id] = native_id
            if saved_options:
                self.options[thread_id] = dict(saved_options)
            if saved_skills is not None:
                self.skill_contexts.setdefault(thread_id, saved_skills)
            if resolved_model is not None:
                self.resolved_models[thread_id] = resolved_model
            if effective_permission is not None:
                self.effective_permissions[thread_id] = effective_permission
            elif saved_options.get("permission_mode"):
                self.effective_permissions[thread_id] = saved_options["permission_mode"]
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
                    existing_turn.pop("termination", None)
                self.turns[thread_id] = existing_turn
                self.turn_events[active_turn_id] = threading.Event()
                self.delivery_turns[thread_id] = {"id": active_turn_id, "batch": None, "accepted": True}
                if active_request_id:
                    self.active_request_ids[thread_id] = active_request_id
                    future = connection.bind_pending_request(
                        active_request_id,
                        on_response=lambda outcome, tid=thread_id, t_id=active_turn_id, r_id=active_request_id:
                            self._prompt_done(tid, t_id, outcome, request_id=r_id),
                    )
                    self.prompt_futures[thread_id] = future

            for key, entry in approvals.items():
                self.requests[key] = (thread_id, entry["request_id"], entry["request"])

        sessions = getattr(projection, "sessions", None) if projection is not None else None
        if sessions is not None:
            with sessions.lock:
                sessions.loaded.add(thread_id)
                sessions.loaded_clients[thread_id] = "antigravity"
                if active_turn_id:
                    sessions.active[thread_id] = active_turn_id
                existing_ids = {r.get("id") for r in sessions.requests.values()}
                for key, entry in approvals.items():
                    if key not in existing_ids:
                        method, params = self._approval_display(thread_id, active_turn_id, entry["request"])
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

    def _context_usage(self, thread_id, update):
        if any(type(update.get(key)) is not int or update[key] < 0 for key in ("used", "size")):
            return
        # Read the saved threshold outside the provider lock, and only when a
        # compaction result is waiting to be measured.
        threshold = (auto_compact_threshold(self.store)
                     if self.auto_compaction.get(thread_id, {}).get("measure") else None)
        with self.lock:
            self.context_used[thread_id] = update["used"]
            state = self.auto_compaction.get(thread_id)
            compacting = self.turns.get(thread_id, {}).get("trigger", {}).get("kind") == "contextCompaction"
            if state and state.get("measure") and not compacting:
                # The first occupancy after compaction measures its result.
                state["measure"] = False
                if threshold is None:
                    threshold = auto_compact_threshold(self.store)
                state["floor"] = update["used"] if threshold and update["used"] >= threshold else None
        native_id = self.native.get(thread_id)
        if not native_id:
            return

        def record_usage():
            try:
                self.store.usage.record_unavailable(
                    thread_id,
                    provider="antigravity",
                    native_id=native_id,
                    note="Antigravity ACP reports context occupancy; cumulative token consumption is unsupported",
                )
                self.store.usage.record_context(
                    thread_id,
                    provider="antigravity",
                    native_id=native_id,
                    used=update.get("used"),
                    limit=update.get("size"),
                )
                self._emit(
                    "thread/usage/updated",
                    thread_id,
                    usage=self.store.usage.summary(thread_id, provider="antigravity"),
                )
            except Exception:
                logging.getLogger(__name__).warning("Could not capture Antigravity context usage")

        run_or_capture_write(record_usage, required=False)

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
                        turn["termination"] = {"origin": "runtime", "reason": "runtime_state_lost", "execution": "unknown"}
                    self._unconfirmed_tools(turn, "The session ended before Antigravity reported this tool's outcome.")
            history["status"] = {"type": "active" if active else "idle"}
            return history

    def discard_persisted_completion(self, thread_id, terminal_turns):
        """Release only the completion represented by a committed snapshot."""
        with self.lock:
            completed = self.completed.get(thread_id)
            if completed is not None and terminal_turns.get(completed["id"]) == completed["status"]:
                self.completed.pop(thread_id)

    @staticmethod
    def _unconfirmed_tools(turn, reason):
        """Turn termination is not evidence that an individual tool stopped."""
        changed = []
        for item in turn.get("items", []):
            if item.get("type") == "mcpToolCall" and item.get("status") == "inProgress":
                item.update(status="unknown", statusReason=reason)
                changed.append(copy.deepcopy(item))
        return changed

    @staticmethod
    def _options(params):
        mode = params.get("permissionMode") or legacy_mode("antigravity", params.get("approvalPolicy") == "never")
        return {"cwd": params["cwd"], "model": params.get("model"),
                "permission_mode": mode, "yolo": mode == "yolo"}

    def permission_modes(self, cwd):
        with self.catalog_lock:
            if cwd in self.permission_catalogs:
                return copy.deepcopy(self.permission_catalogs[cwd])
            catalog = self._probe(cwd, self._mode_catalog)
            if not catalog:
                raise CoordinationError("Antigravity did not advertise permission modes.")
            self.permission_catalogs[cwd] = catalog
            return copy.deepcopy(catalog)

    def _probe(self, cwd, read):
        """Read a disposable native session, with the signed-out CLI fallback."""
        for fallback in (False, True):
            probe = self.connection_factory(self.store, lambda message: None, {"cwd": cwd, **self._runtime_option()})
            try:
                probe.initialize()
                authenticate(probe)
                return read(probe, probe.request("session/new", {"cwd": cwd, "mcpServers": []}))
            except Exception as exc:
                if fallback or not self._cli_signed_out(probe, exc):
                    raise
            finally:
                probe.close()

    @staticmethod
    def _mode_catalog(connection, session):
        """Native modes plus process-level YOLO for agy acp, which has no YOLO mode."""
        catalog = acp_modes(session)
        runtime = str(getattr(connection, "runtime_identity", None) or "")
        if catalog and runtime.startswith("cli:") and not any(mode["id"] == "yolo" for mode in catalog):
            catalog.append(dict(YOLO_MODE))
        return catalog

    @staticmethod
    def _native_mode(connection, mode, offered):
        """Return the native mode to apply, or None when the process enforces it."""
        ids = {entry["id"] for entry in offered}
        if not offered:
            if mode not in {"default", "yolo"}:
                raise CoordinationError("Antigravity did not advertise this permission mode.")
            return mode
        if mode in ids:
            validate_mode(mode, offered)
            return mode
        if mode == "yolo" and getattr(connection, "skips_permissions", False):
            return None
        alias = MODE_ALIASES.get(mode)
        if alias in ids:
            validate_mode(alias, offered)
            return alias
        validate_mode(mode, offered)
        return mode

    def _preferred_runtime(self):
        """The runtime a new process uses, or None when none resolves.

        After the agy CLI reports that it is signed out, a signed-in
        standalone server keeps existing conversations working for a while
        instead of failing every resume.
        """
        signed_out = self.cli_signed_out_at is not None and time.monotonic() - self.cli_signed_out_at < CLI_SIGN_IN_RETRY_SECONDS
        try:
            if signed_out:
                try:
                    return resolve_runtime(self.store, server_only=True)
                except CoordinationError:
                    pass
            return resolve_runtime(self.store)
        except CoordinationError:
            return None

    def _runtime_current(self, connection):
        """Whether an idle connection runs the runtime a new process would use."""
        identity = getattr(connection, "runtime_identity", None)
        if identity is None:
            return True
        preferred = self._preferred_runtime()
        # Keep a working process when no replacement can start.
        return preferred is None or identity == preferred.identity

    def _cli_signed_out(self, connection, error):
        """Record a signed-out agy CLI when a signed-in server can take over."""
        identity = str(getattr(connection, "runtime_identity", None) or "")
        if getattr(error, "code", None) != -32000 or not identity.startswith("cli:") or not server_signed_in(self.store):
            return False
        try:
            fallback = resolve_runtime(self.store, server_only=True)
        except CoordinationError:
            return False
        if fallback.kind != "server":
            return False  # An explicitly configured CLI is always used.
        self.cli_signed_out_at = time.monotonic()
        return True

    def steering_supported(self, thread_id):
        connection = self.connections.get(thread_id)
        return bool(connection is not None and steerable(connection))

    def permission_state(self, thread_id):
        return self.effective_permissions.get(thread_id) if thread_id in self.connections else None

    def _options_match(self, thread_id, options) -> bool:
        saved = self.options.get(thread_id)
        if saved is None:
            return False
        resolved = self.resolved_models.get(thread_id)
        return {**saved, "model": saved.get("model") or resolved} == {
            **options,
            "model": options.get("model") or resolved,
        }

    def _bound_options(self, thread_id, options):
        """Add the pinned revision and agent; return the append text for bound threads."""
        options = {key: value for key, value in options.items() if key not in {"instructionRevision", "primaryAgent"}}
        binding = instruction_bindings.load(self.store, thread_id)
        if binding is not None:
            instruction_bindings.verify_primary_agent(binding, options["cwd"], self.store)
            text = instruction_bindings.compose(self.store, thread_id, binding)
            revision, agent = binding.revision, binding.primary_agent
        elif thread_id in self.pending_bindings:
            revision, agent, text = self.pending_bindings[thread_id]
        else:
            return options, None
        options["instructionRevision"] = revision
        if agent:
            options["primaryAgent"] = agent
        return options, text

    def bound_append(self, thread_id):
        return self.append_texts.get(thread_id)

    def _connection(self, thread_id, options, *, _fallback=False):
        options, append = self._bound_options(thread_id, options)
        current = self.connections.get(thread_id)
        # Callers start turns only while idle, so a process from an older
        # runtime (for example ACP 1.3.0 before agy acp was installed) can be
        # replaced here; the saved native session resumes in the new process.
        if current and (current.closed or current.process.poll() is not None or not self._options_match(thread_id, options)
                        or (thread_id not in self.turns and not self._runtime_current(current))):
            self.connections.pop(thread_id, None)
            current.close()
            current = None
        if current:
            return current
        with self.store._connection() as db:
            row = db.execute("SELECT native_id, native_session_id, options_json FROM antigravity_sessions WHERE thread_id = ?",
                             (thread_id,)).fetchone()
        saved_state = _saved_state(row)
        saved_skills = SkillContext.from_record(saved_state.get("_skill_context"))
        if saved_skills is not None:
            self.skill_contexts.setdefault(thread_id, saved_skills)
        retired = retired_native(row, saved_state)
        if retired is not None:
            # Storage retention removed this native session after the thread
            # stayed archived. Start a new one; the first turn explains why.
            self.retired_sessions[thread_id] = retired
            row = None
        connection = None

        def on_message(message):
            # A retired process can still drain buffered output while closing.
            # It must never complete or append to a replacement process's turn.
            if connection is not None and self.connections.get(thread_id) is connection:
                self._message(thread_id, message)

        connection = self.connection_factory(
            self.store,
            on_message,
            {**options, **self._runtime_option(), "threadId": thread_id,
             "on_auth_failure": lambda error: self._auth_failed(thread_id, error)},
        )
        self.connections[thread_id] = connection
        try:
            initialized = connection.initialize()
            authenticate(connection)
            params = {"cwd": options["cwd"], "mcpServers": []}
            method = "session/new"
            saved_native = (row["native_session_id"] or row["native_id"]) if row else None
            collector = None
            caps = initialized.get("agentCapabilities") or {}
            append_meta = None
            if append is not None:
                supported = (((caps.get("_meta") or {}).get("antigravity") or {}).get("systemPrompt") or {}).get("append")
                if supported is not True:
                    raise CoordinationError("This Antigravity runtime can't apply thread instructions. "
                                            "Update agy, then reopen the thread.")
                # Sent on every resume or load, never on session/new: agy saves
                # new-session text permanently and accumulates later edits.
                append_meta = {"antigravity": {"systemPrompt": {"append": append}}}
            if saved_native:
                self.native[thread_id] = saved_native
                if "resume" in caps.get("sessionCapabilities", {}):
                    method = "session/resume"
                elif caps.get("loadSession"):
                    method = "session/load"
                else:
                    raise CoordinationError("This Antigravity runtime cannot resume saved sessions. Update it before continuing.")
                params["sessionId"] = saved_native
                if append_meta is not None:
                    params["_meta"] = append_meta
                collector = ACPReplayCollector(thread_id, provider="antigravity", unknown_empty_tool_result=True)
                self._replay_collectors[thread_id] = collector
            try:
                session = connection.request(method, params)
            finally:
                self._replay_collectors.pop(thread_id, None)
            native_id = saved_native if saved_native else session["sessionId"]
            if not saved_native and append_meta is not None:
                # Apply the text to the new, empty session for this process.
                reopen = ("session/resume" if "resume" in caps.get("sessionCapabilities", {})
                          else "session/load" if caps.get("loadSession") else None)
                if reopen is None:
                    raise CoordinationError("This Antigravity runtime can't apply thread instructions. "
                                            "Update agy, then reopen the thread.")
                connection.request(reopen, {"cwd": options["cwd"], "mcpServers": [], "sessionId": native_id,
                                            "_meta": append_meta})
            connection.native_session_id = native_id
            # Save identity before settings requests; a failed selection must
            # never silently create a replacement native conversation.
            with self.store._connection() as db:
                db.execute(
                    """INSERT INTO antigravity_sessions (thread_id, native_id, channel, native_session_id)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(thread_id) DO UPDATE SET
                        native_id = excluded.native_id,
                        channel = excluded.channel,
                        native_session_id = excluded.native_session_id""",
                    (thread_id, native_id, getattr(connection, "channel", None), native_id),
                )
                self.initial_prompt.bind(db, thread_id, native_id, resumed=saved_native is not None)
            self.native[thread_id] = native_id
            if collector is not None:
                replayed_turns = collector.finalize()
                if reconcile_replayed_history(self.store, self.on_event, thread_id, replayed_turns):
                    self.initial_prompt.confirm(thread_id)
            if saved_native:
                try:
                    self.store.usage.record_unavailable(thread_id, provider="antigravity", native_id=native_id,
                        note="Antigravity ACP reports context occupancy; cumulative token consumption is unsupported")
                except Exception:
                    logging.getLogger(__name__).warning("Could not record Antigravity usage availability")
            self.catalog = model_catalog(session)
            self.catalog_from_models = bool((session.get("models") or {}).get("availableModels"))
            model = options.get("model")
            self.resolved_models[thread_id] = model or current_model(session)
            if model:
                if not any(m["model"] == model for m in self.catalog):
                    raise CoordinationError(f"Antigravity model '{model}' is unavailable for this account. Choose an available model.")
                if model in config_model_values(session):
                    connection.request("session/set_config_option", {"sessionId": native_id, "configId": "model", "value": model})
                else:
                    # agy acp 1.5 selects combined model and thinking-level IDs here.
                    connection.request("session/set_model", {"sessionId": native_id, "modelId": model})
            mode = options["permission_mode"]
            native_mode = self._native_mode(connection, mode, acp_modes(session))
            mode_option = next((o for o in session.get("configOptions", []) if o.get("category") == "mode" or o.get("id") == "mode"), None)
            if native_mode is None:
                pass  # agy acp enforces YOLO for the whole process.
            elif mode_option:
                applied = connection.request("session/set_config_option", {"sessionId": native_id, "configId": mode_option["id"], "value": native_mode})
                if acp_current_mode(applied) not in (None, native_mode):
                    raise CoordinationError("Antigravity did not apply the selected permission mode; no turn was started.")
            else:
                connection.request("session/set_mode", {"sessionId": native_id, "modeId": native_mode})
            self.effective_permissions[thread_id] = mode
            self.options[thread_id] = dict(options)
            if append is not None:
                self.append_texts[thread_id] = append
            else:
                self.append_texts.pop(thread_id, None)
            self._persist_session_state(thread_id)
            if thread_id in self.initial_prompt.pending:
                self.skill_contexts[thread_id] = prepare_skills(self.store, options["cwd"])
            return connection
        except Exception as exc:
            self.connections.pop(thread_id, None)
            connection.close()
            if not _fallback and self._cli_signed_out(connection, exc):
                # Resume with the signed-in standalone server instead.
                return self._connection(thread_id, options, _fallback=True)
            raise

    def prewarm(self, thread_id):
        """Start agy acp and resume the native session before the next message.

        After a runtime restart the first turn otherwise waits for the process,
        the ACP handshake and the session load. This holds the prompt lock, so a
        turn that starts meanwhile waits for this start and reuses it.
        """
        with self._prompt_lock(thread_id):
            with self.lock:
                options = self.options.get(thread_id)
                if self.closed or options is None or thread_id in self.turns:
                    return False
                options = dict(options)
            current = self.connections.get(thread_id)
            if current is not None and not current.closed and current.process.poll() is None and self._options_match(thread_id, options):
                return False
            self._connection(thread_id, options)
            return True

    def release(self, thread_id):
        """Stop an idle conversation's Antigravity process.

        The next turn or prewarm starts a new process that resumes the native
        session. A starting or running turn, a pending request, a command that
        outlived its turn, or a file in the process's scratch directory, which
        closing removes, keeps the process.
        """
        prompt = self._prompt_lock(thread_id)
        if not prompt.acquire(blocking=False):
            return False  # A turn or prewarm is starting; the next sweep retries.
        try:
            with self.lock:
                if thread_id in self.turns or any(value[0] == thread_id for value in self.requests.values()):
                    return False
                connection = self.connections.get(thread_id)
            if connection is None:
                return True
            if connection.process.poll() is None and (_runs_commands(connection) or _holds_scratch_files(connection)):
                return False
            with self.lock:
                self.connections.pop(thread_id, None)
            connection.close()
            self._persist_session_state(thread_id)
            return True
        finally:
            prompt.release()

    def _runtime_option(self):
        """Select the fallback runtime explicitly only while it is in effect."""
        if self.cli_signed_out_at is None:
            return {}
        runtime = self._preferred_runtime()
        return {"runtime": runtime} if runtime is not None else {}

    def _prompt_lock(self, thread_id):
        with self.lock:
            return self.prompt_locks.setdefault(thread_id, threading.RLock())

    def compacting(self, thread_id):
        with self.lock:
            return self.turns.get(thread_id, {}).get("trigger", {}).get("kind") == "contextCompaction"

    def auto_compaction_due(self, thread_id):
        """Whether the idle thread's observed context warrants automatic compaction.

        One attempt per ordinary turn. An attempt that failed, or left the
        context above the threshold, waits until the context grows by another
        quarter of the threshold, so compaction never repeats back to back.
        """
        threshold = auto_compact_threshold(self.store)
        with self.lock:
            used = self.context_used.get(thread_id)
            state = self.auto_compaction.get(thread_id, {})
            if (not threshold or self.closed or used is None or used < threshold or state.get("attempted")
                    or thread_id in self.turns or thread_id not in self.options or thread_id in self.update_stopping):
                return False
            floor = state.get("floor")
            if floor is not None and used < floor + max(1, threshold // 4):
                return False
        return self.supports_compaction(thread_id) is True

    def begin_auto_compaction(self, thread_id):
        with self.lock:
            previous = self.auto_compaction.get(thread_id, {})
            self.auto_compaction[thread_id] = {"attempted": True, "before": self.context_used.get(thread_id),
                                               "floor": previous.get("floor"), "measure": False}

    def auto_compaction_failed(self, thread_id):
        """A rejected start: retry only after the context grows further."""
        with self.lock:
            state = self.auto_compaction.setdefault(thread_id, {"attempted": True})
            state["floor"] = state.get("before") or self.context_used.get(thread_id) or 0

    def _observed_compaction(self, thread_id):
        """The capability this native session advertised, live or saved before a handover."""
        connection = self.connections.get(thread_id)
        supported = advertised_compaction(connection, self.native.get(thread_id))
        if supported is None:
            retained = getattr(connection, "retained_compaction", None)
            supported = retained if isinstance(retained, bool) else None
        return supported

    def supports_compaction(self, thread_id):
        supported = self._observed_compaction(thread_id)
        connection = self.connections.get(thread_id)
        name = str(getattr(connection, "agent_name", None) or "").strip().lower()
        if supported is None and name:
            # A process retained across an upgrade may predate catalog capture.
            if name == SERVER_AGENT:
                return False
            if name == CLI_AGENT and supports_native_compaction(connection.agent_version):
                return True
        return supported

    def request(self, method, params=None):
        if method in {"turn/start", "thread/compact/start"}:
            # Serialize native prompt starts. Stop itself never waits here.
            with self._prompt_lock(params["threadId"]):
                return self._request(method, params)
        return self._request(method, params)

    def _request(self, method, params=None):
        if self.closed:
            raise CoordinationError("Antigravity connection is closed. Restart Ribbon Field.")
        params = params or {}
        thread_id = params.get("threadId")
        if method == "model/list":
            with self.catalog_lock:
                if self.catalog is None:
                    root = provider_directory(self.store)
                    root.mkdir(parents=True, exist_ok=True)
                    self.catalog = self._probe(str(root), lambda probe, session: model_catalog(session))
                if not self.catalog:
                    raise CoordinationError("Antigravity did not offer any models for this Google account.")
                return {"data": self.catalog}
        if method == "thread/start":
            thread_id = str(uuid.uuid4())
            options = self._options(params)
            if params.get("instructionRevision"):
                # The prepared binding is saved only after this call returns.
                self.pending_bindings[thread_id] = (params["instructionRevision"], params.get("primaryAgent"),
                                                    params.get("developerInstructions") or "")
            try:
                self._connection(thread_id, options)
            finally:
                self.pending_bindings.pop(thread_id, None)
            return {"thread": self._history(thread_id), "model": self.resolved_models.get(thread_id), "reasoningEffort": None}
        if method == "thread/resume":
            self.options[thread_id] = self._options(params)
            return {"thread": self._history(thread_id, include_turns=not params.get("excludeTurns", False)), "model": params.get("model"), "reasoningEffort": None}
        if method == "thread/read":
            return {"thread": self._history(thread_id, include_turns=params.get("includeTurns", True))}
        if method in {"thread/archive", "thread/unarchive", "thread/name/set"}:
            if method == "thread/archive":
                connection = self.connections.pop(thread_id, None)
                if connection:
                    connection.close()
                self._persist_session_state(thread_id)
            return {}
        if method == "turn/steer":
            return self._steer(thread_id, params)
        if method in {"turn/start", "thread/compact/start"}:
            compact = method == "thread/compact/start"
            if thread_id in self.turns:
                raise CoordinationError("An Antigravity turn is already running.")
            self.update_stopping.discard(thread_id)
            options = self._options(params)
            connection = self._connection(thread_id, options)
            if compact and not self.supports_compaction(thread_id):
                raise ProviderCommandRejected("This Antigravity runtime did not advertise /compact.")
            if not compact:
                with self.lock:
                    if thread_id in self.auto_compaction:
                        self.auto_compaction[thread_id]["attempted"] = False
            prompt = []
            initial = not compact and thread_id in self.initial_prompt.pending
            changes = None if compact else self.store.threads.observe_context(thread_id, initial=initial)
            if initial:
                skills = self.skill_contexts.get(thread_id)
                if skills is None or not skills.available:
                    skills = self.skill_contexts[thread_id] = prepare_skills(self.store, options["cwd"])
                prompt.append({"type": "text", "text": coordination_bootstrap(
                    self.store, thread_id, skill_path=skills.coordination_skill, provider_guidance=skills.guidance,
                    # A bound thread already carries the static prefix in its system prompt.
                    include_thread_instructions=self.bound_append(thread_id) is None)})
                retired = self.retired_sessions.get(thread_id)
                if retired is not None:
                    prompt.append({"type": "text", "text": retired_session_notice(thread_id, retired)})
            else:
                if changes:
                    prompt.append({"type": "text", "text": "Updated coordination context: " + json.dumps(changes, sort_keys=True)})
                if not compact:
                    skills = self.skill_contexts.get(thread_id)
                    if skills is None or not skills.available:
                        # The conversation's skill paths were never recorded or
                        # retention removed them; give it the current ones.
                        skills = self.skill_contexts[thread_id] = prepare_skills(self.store, options["cwd"])
                        prompt.append({"type": "text", "text": refresh_notice(skills)})
            prompt.extend(self._prompt_parts(params["input"]))
            turn = {"id": str(uuid.uuid4()), "status": "inProgress", "items": [
                {"id": str(uuid.uuid4()), "type": "userMessage", "content": application_context.authored_parts(params["input"])}]}
            if compact:
                turn["trigger"] = {"kind": "contextCompaction"}
                self.compaction_started[turn["id"]] = time.time()
            delivery = params.get("_coordination_delivery", False)
            # A runtime origin (delivery, wake, schedule, external work) marks input no person typed.
            input_origin = params.get("_input_origin") or ("coordination_delivery" if delivery else None)
            notice = None if compact else self.conversation_sync.begin(thread_id, turn["id"],
                "\n".join(part["text"] for part in application_context.authored_parts(params["input"]) if part["type"] == "text"),
                allow_consent=not input_origin, origin=input_origin)
            if notice:
                prompt.insert(0, {"type": "text", "text": notice})
            with self.lock:
                self.turns[thread_id] = turn
                self.turn_events[turn["id"]] = threading.Event()
                self.delivery_turns[thread_id] = {"id": turn["id"], "batch": None, "accepted": False}
            self._emit("turn/started", thread_id, turn=copy.deepcopy(turn))
            try:
                self._submit_prompt(thread_id, turn["id"], connection, prompt, supplied=delivery or compact)
            except Exception as exc:
                self._finish(thread_id, "failed", str(exc),
                             termination={"origin": "runtime", "reason": "submission_error", "execution": "unknown"})
                raise
            return {"turn": copy.deepcopy(turn)}
        if method == "turn/interrupt":
            origin, reason = ("runtime", "backend_update") if params.get("runtimeUpdate") else ("user", "turn_interrupt")
            with self.lock:
                turn = self.turns.get(thread_id)
                if not turn or turn["id"] != params["turnId"]:
                    raise CoordinationError("The active Antigravity turn changed or finished.")
                pending_approval = any(value[0] == thread_id for value in self.requests.values())
                if params.get("runtimeUpdate"):
                    if pending_approval:
                        raise CoordinationError("Antigravity is waiting for an approval or answer; the update did not stop this turn.")
                    self.update_stopping.add(thread_id)
                turn_id = turn["id"]
                turn_event = self.turn_events.setdefault(turn_id, threading.Event())
                state = self.delivery_turns.get(thread_id)
                if state is not None:
                    state["interrupt_termination"] = {"origin": origin, "reason": reason}
                    if not params.get("runtimeUpdate"):
                        state["user_cancel_requested"] = True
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
                self._finish(thread_id, "interrupted", expected_turn_id=turn_id,
                             termination={"origin": origin, "reason": reason, "execution": "unknown"})
                with self.lock:
                    if self.connections.get(thread_id) is connection:
                        self.connections.pop(thread_id, None)
                if connection is not None:
                    connection.close()
                self._persist_session_state(thread_id)
            return {}
        raise CoordinationError(f"Antigravity does not support {method}.")

    @staticmethod
    def _prompt_parts(inputs):
        parts = []
        for part in inputs:
            if part["type"] == "text":
                parts.append({"type": "text", "text": part["text"]})
            elif part["type"] == "image":
                header, data = part["url"].split(",", 1)
                parts.append({"type": "image", "mimeType": header[5:].split(";")[0], "data": data})
        return parts

    def _steer(self, thread_id, params):
        """Steer the running turn by sending another native prompt (agy acp 1.5+).

        agy acp resolves the in-flight session/prompt with end_turn as soon as
        a second prompt arrives, then completes the steered work under the
        second request. The Ribbon Field turn therefore follows the newest
        prompt request; superseded responses never complete it.
        """
        with self.lock:
            turn = self.turns.get(thread_id)
            if not turn or turn["id"] != params.get("expectedTurnId"):
                raise CoordinationError(STEER_CHANGED)
            if turn.get("trigger", {}).get("kind") == "contextCompaction":
                raise ProviderCommandRejected("Wait for compaction to finish before steering.")
            connection = self.connections.get(thread_id)
            native_id = self.native.get(thread_id)
            if connection is None or native_id is None or connection.closed:
                raise ProviderCommandRejected("Antigravity disconnected. Stop the turn and send again.")
            if not steerable(connection):
                raise ProviderCommandRejected(
                    "This Antigravity runtime does not support steering. Queue the message or stop the turn first.")
            if thread_id in self.update_stopping:
                raise ProviderCommandRejected("This Antigravity turn is stopping for a backend update. Send again after it continues.")
            if any(entry[0] == thread_id for entry in self.requests.values()):
                raise ProviderCommandRejected("Antigravity is waiting for an approval or answer. Respond to it before steering.")
            state = self.delivery_turns.get(thread_id)
            previous = self.active_request_ids.get(thread_id)
            if state is None or previous is None:
                raise ProviderCommandRejected("The Antigravity turn is starting. Wait a moment before steering.")
            turn_id = turn["id"]
            user = {"id": str(uuid.uuid4()), "type": "userMessage", "content": application_context.authored_parts(params["input"])}
            request_id = str(uuid.uuid4())
            # Record before writing: the superseded response can arrive as
            # soon as the provider reads the new prompt.
            turn["items"].append(user)
            self.active_request_ids[thread_id] = request_id
        def roll_back():
            with self.lock:
                if user in turn["items"]:
                    turn["items"].remove(user)
                restored = self.active_request_ids.get(thread_id) == request_id and self.turns.get(thread_id) is turn
                if restored:
                    self.active_request_ids[thread_id] = previous
                return restored, self.superseded_outcomes.pop((thread_id, previous), None)

        def settle_rollback():
            restored, outcome = roll_back()
            if restored and outcome is not None:
                # The original prompt finished meanwhile; apply its outcome
                # first, so a failing save below cannot strand the turn.
                self._prompt_done(thread_id, turn_id, outcome, request_id=previous)
            try:
                self._persist_session_state(thread_id)
            except Exception:  # noqa: BLE001 -- the caller reports the original failure.
                logging.getLogger(__name__).warning("Could not save the restored Antigravity request binding")

        try:
            # Persist the new request binding before the provider can receive
            # it, so a restart reattaches to the prompt that owns the turn.
            self._persist_session_state(thread_id)
            with self.lock:
                # An approval or completion can arrive during the save; the
                # steering contract is enforced at the moment of writing.
                if self.turns.get(thread_id) is not turn or self.active_request_ids.get(thread_id) != request_id:
                    raise ProviderCommandRejected(STEER_CHANGED)
                if any(entry[0] == thread_id for entry in self.requests.values()):
                    raise ProviderCommandRejected(
                        "Antigravity is waiting for an approval or answer. Respond to it before steering.")
        except Exception:
            settle_rollback()
            raise
        submit_kwargs = {"request_id": request_id} if accepts_keyword(connection.submit, "request_id") else {}
        use_on_response = accepts_keyword(connection.submit, "on_response")
        if use_on_response:
            submit_kwargs["on_response"] = lambda outcome, tid=thread_id, t_id=turn_id, r_id=request_id: \
                self._prompt_done(tid, t_id, outcome, request_id=r_id)
        try:
            future = connection.submit("session/prompt", {"sessionId": native_id, "prompt": self._prompt_parts(params["input"])},
                                       **submit_kwargs)
        except ProviderCommandRejected:
            # Proven not written: restore the previous prompt's ownership.
            settle_rollback()
            raise
        except Exception as exc:
            # The provider may have received the steer. Neither prompt can be
            # trusted to own the turn, so fail it and retire the process, as
            # an uncertain turn start does; the message stays visible.
            self._emit("item/completed", thread_id, turnId=turn_id, item=copy.deepcopy(user))
            self._finish(thread_id, "failed", f"Antigravity may not have received the steering message: {exc}",
                         expected_turn_id=turn_id,
                         termination={"origin": "runtime", "reason": "submission_error", "execution": "unknown"})
            raise
        with self.lock:
            if self.active_request_ids.get(thread_id) == request_id:
                self.prompt_futures[thread_id] = future
            self.superseded_outcomes.pop((thread_id, previous), None)
        if not use_on_response:
            future.add_done_callback(lambda result, r_id=request_id: self._prompt_done(thread_id, turn_id, result, request_id=r_id))
        self._persist_session_state(thread_id)
        self._emit("item/completed", thread_id, turnId=turn_id, item=copy.deepcopy(user))
        return {"turnId": turn_id}

    def _superseded(self, thread_id, request_id, outcome):
        """Retain a response that no longer owns the turn. Requires ``self.lock``."""
        current = self.active_request_ids.get(thread_id)
        if request_id is None or current in (None, request_id):
            return False
        self.superseded_outcomes[(thread_id, request_id)] = outcome
        return True

    def _prompt_done(self, thread_id, turn_id, future, *, request_id=None):
        with self.lock:
            if self.turns.get(thread_id, {}).get("id") != turn_id or self._superseded(thread_id, request_id, future):
                return
        def finish(status, error=None, *, reason, origin="provider", execution="unknown"):
            self._finish(thread_id, status, error, expected_turn_id=turn_id, expected_request_id=request_id,
                         outcome=future, termination={"origin": origin, "reason": reason, "execution": execution})
        try:
            result = future.result()
            with self.lock:
                compact = self.turns.get(thread_id, {}).get("trigger", {}).get("kind") == "contextCompaction"
            if not compact:
                run_or_capture_write(lambda: self.initial_prompt.confirm(thread_id), required=True)
            reason = result.get("stopReason", "end_turn")
            error = self._runtime_failure(thread_id)
            if error:
                finish("failed", error, reason=reason)
                return
            with self.lock:
                turn = self.turns.get(thread_id, {})
                if turn.get("id") != turn_id:
                    return
                items = turn.get("items", [])
                last_tool = max((index for index, item in enumerate(items)
                                 if item.get("type") == "mcpToolCall"), default=-1)
                # A steered turn needs an answer after the latest user message.
                last_user = max((index for index, item in enumerate(items)
                                 if item.get("type") == "userMessage"), default=-1)
                answered = any(item.get("type") == "agentMessage" and item.get("text", "").strip()
                               for item in items[max(last_tool, last_user) + 1:])
                delivery_state = self.delivery_turns.get(thread_id) or {}
                interrupt_termination = delivery_state.get("interrupt_termination")
                user_cancelled = delivery_state.get("user_cancel_requested", False)
                execution = "unknown" if any(i.get("type") == "mcpToolCall" and
                    i.get("status") in {"inProgress", "unknown"} for i in items) else "ended"
            if interrupt_termination is not None:
                finish("interrupted", reason=interrupt_termination["reason"],
                       origin=interrupt_termination["origin"], execution="unknown")
            elif reason in {"cancelled", "canceled"}:
                finish("interrupted", reason=reason, origin="user" if user_cancelled else "provider")
            elif reason in {"max_tokens", "max_turn_requests"}:
                finish("failed", "Antigravity reached " + reason.replace("_", " ") +
                       ". Review the saved work before continuing.", reason=reason, execution=execution)
            elif reason != "end_turn":
                finish("failed", f"Antigravity stopped the prompt ({reason}). Review the response and native session before continuing.",
                       reason=reason, execution=execution)
            elif compact:
                # File reads stay outside the lock; a missing transcript leaves only the token count.
                checkpoint = self._compaction_checkpoint(thread_id, turn_id)
                with self.lock:
                    if self.turns.get(thread_id) is not turn:
                        return
                    item = {"id": turn_id + "-compaction", "type": "contextCompaction"}
                    usage = turn["trigger"].get("contextTokens")
                    if usage is not None:
                        item["detail"] = f"Antigravity reported {usage:,} context tokens."
                    if checkpoint:
                        item["summary"] = checkpoint["summary"]
                        item["summaryCreatedAt"] = checkpoint["createdAt"]
                    turn["items"].append(item)
                self._emit("item/completed", thread_id, turnId=turn_id, item=item)
                finish("completed", reason=reason, execution="ended")
            elif not answered:
                finish("failed", "Antigravity ended the prompt without a response after its tools. "
                       "The connection has been reset. Send a message to continue in the same conversation; "
                       "review saved tool outcomes before repeating any actions.", reason=reason,
                       execution=execution if last_tool >= 0 else "unknown")
            else:
                self._confirm_delivery(thread_id)
                finish("completed", reason=reason, execution=execution)
        except Exception as exc:
            with self.lock:
                interrupt_termination = (self.delivery_turns.get(thread_id) or {}).get("interrupt_termination")
            if interrupt_termination is not None:
                finish("interrupted", reason=interrupt_termination["reason"],
                       origin=interrupt_termination["origin"], execution="unknown")
            else:
                finish("failed", str(exc), origin="runtime", reason="prompt_error")

    def _runtime_failure(self, thread_id):
        # ACP 1.3.0 emits these runtime diagnostics as assistant text followed
        # by end_turn, including when its inner agent has already died. Match
        # only its known diagnostic prefixes, after streaming chunks coalesce.
        with self.lock:
            items = self.turns.get(thread_id, {}).get("items", [])
            item = next((item for item in reversed(items) if item.get("type") == "agentMessage"), {})
            text = item.get("text", "").strip()
        if text.startswith("Agent connection was lost and could not be re-established:"):
            return text
        if text.startswith(EXECUTION_ERROR_PREFIX):
            # The inner agent ends after this diagnostic; a reused process
            # fails the next prompt with "Failed to rebuild agent".
            return EXECUTION_ERROR_PREFIX + _collapse_repeated_detail(
                text[len(EXECUTION_ERROR_PREFIX):]) + EXECUTION_ERROR_GUIDANCE
        return turn_notice(items)

    def _submit_prompt(self, thread_id, turn_id, connection, prompt, *, supplied=False):
        batch = None if supplied else self.delivery.prepare(thread_id, turn_id)
        if batch:
            prompt = [{"type": "text", "text": batch["text"]}, *prompt]
        request_id = str(uuid.uuid4())
        with self.lock:
            state = self.delivery_turns.get(thread_id)
            if self.closed or not state or state["id"] != turn_id:
                return  # Stop won before submission.
            self.delivery.attempted(turn_id, batch, provider_turn_id=turn_id)
            state.update(batch=batch, accepted=False)
            self.active_request_ids[thread_id] = request_id
        self._persist_session_state(thread_id)
        submit_kwargs = {"request_id": request_id} if accepts_keyword(connection.submit, "request_id") else {}
        use_on_response = accepts_keyword(connection.submit, "on_response")
        if use_on_response:
            submit_kwargs["on_response"] = lambda outcome, tid=thread_id, t_id=turn_id, r_id=request_id: \
                self._prompt_done(tid, t_id, outcome, request_id=r_id)
        future = connection.submit("session/prompt", {"sessionId": self.native[thread_id], "prompt": prompt}, **submit_kwargs)
        with self.lock:
            if self.active_request_ids.get(thread_id) == request_id:
                self.prompt_futures[thread_id] = future
        if not use_on_response:
            future.add_done_callback(lambda result, r_id=request_id: self._prompt_done(thread_id, turn_id, result, request_id=r_id))

    def _confirm_delivery(self, thread_id):
        with self.lock:
            state = self.delivery_turns.get(thread_id)
            if not state or state["accepted"]:
                return
            turn_id, batch = state["id"], state["batch"]
            state["accepted"] = True
        if batch:
            run_or_capture_write(
                lambda: self.delivery.submitted(thread_id, turn_id, batch),
                required=True,
            )

    # Steering is user input only. ACP has no safe in-prompt peer delivery
    # boundary. Peer messages remain durable while native work runs. BrowserInboxWake
    # delivers them on the next idle turn, with its user queue/Stop/Close guards.
    # Never cancel a prompt (or a pending permission) merely to deliver peers.

    def _finish(self, thread_id, status, error=None, *, termination=None, expected_turn_id=None,
                expected_request_id=None, outcome=None):
        with self.lock:
            if expected_turn_id is not None and self.turns.get(thread_id, {}).get("id") != expected_turn_id:
                return
            # A steer can supersede this prompt after its response was read.
            if self._superseded(thread_id, expected_request_id, outcome):
                return
            turn = self.turns.pop(thread_id, None)
            if not turn:
                return
            turn_event = self.turn_events.pop(turn["id"], None)
            if turn_event is not None:
                turn_event.set()
            self.active_request_ids.pop(thread_id, None)
            self.prompt_futures.pop(thread_id, None)
            for key in [key for key in self.superseded_outcomes if key[0] == thread_id]:
                self.superseded_outcomes.pop(key, None)
            state = self.delivery_turns.pop(thread_id, None)
            automatic = self.auto_compaction.get(thread_id)
            if (automatic and automatic.get("attempted") and automatic.get("before") is not None
                    and turn.get("trigger", {}).get("kind") == "contextCompaction"):
                if status == "completed":
                    automatic["measure"] = True
                else:
                    automatic["floor"] = automatic["before"]
            turn["status"] = status
            turn.pop("backgroundCommandCount", None)
            turn["termination"] = termination or {"origin": "runtime", "reason": "unknown", "execution": "unknown"}
            self._unconfirmed_tools(turn,
                "The turn ended before Antigravity reported this tool's outcome.")
            if error:
                turn["error"] = {"message": str(error)}
            # Closing a failed connection can delay the browser callback. Reads
            # must still see the actual outcome, not infer an interruption.
            self.completed[thread_id] = copy.deepcopy(turn)
            self.requests = {k: v for k, v in self.requests.items() if v[0] != thread_id}
            # A live ACP wrapper does not imply a healthy inner agent. Retire
            # failed processes before publishing completion, so the next user
            # send resumes the saved native session in a fresh process. Never
            # replay a failed prompt automatically: its tools may have run.
            connection = self.connections.pop(thread_id, None) if status == "failed" else None
        if state and status != "completed" and state.get("batch"):
            failure_reason = error or "The turn stopped before delivery was confirmed."
            run_or_capture_write(
                lambda: self.delivery.failed(turn["id"], state["batch"], failure_reason),
                required=True,
            )
        if len(turn["items"]) > 1 and turn.get("trigger", {}).get("kind") != "contextCompaction":
            run_or_capture_write(lambda: self.initial_prompt.confirm(thread_id), required=True)
        if connection:
            connection.close()
        self._persist_session_state(thread_id)
        self.compaction_started.pop(turn["id"], None)
        if turn.get("trigger", {}).get("kind") != "contextCompaction":
            self.conversation_sync.finish(thread_id, turn,
                                          silent=lambda: self._silent_turn(thread_id, turn["id"]))
        self._emit("turn/completed", thread_id, turn=copy.deepcopy(turn))

    def _compaction_checkpoint(self, thread_id, turn_id):
        """The summary Antigravity resumes from after this compaction, when its transcript has one."""
        with self.lock:
            native_id = self.native.get(thread_id)
            since = self.compaction_started.pop(turn_id, None)
        try:
            return antigravity_checkpoints.latest_summary(self.brain_roots, native_id, since=since)
        except Exception:
            logging.getLogger(__name__).warning("Could not read the Antigravity compaction summary", exc_info=True)
            return None

    def _silent_turn(self, thread_id, turn_id):
        """True when the agent recorded ``agent-coord turn silent`` for this turn."""
        try:
            with self.store.reading(), self.store._connection() as db:
                row = db.execute("""SELECT silent_requested FROM turn_notification_context
                    WHERE thread_id=? AND turn_key=?""", (thread_id, turn_id)).fetchone()
            return bool(row and row[0])
        except Exception:
            return False

    def _message(self, thread_id, message):
        method, params = message.get("method"), message.get("params", {})
        if method == "disconnected":
            self._finish(thread_id, "failed", params.get("error"),
                         termination={"origin": "runtime", "reason": "disconnected", "execution": "unknown"})
            return
        connection = self.connections.get(thread_id)
        if not connection:
            return
        observed = self._observed_compaction(thread_id)
        if observe_command_catalog(connection, method, params):
            # Save a changed capability so a later backend handover retains it.
            # A session still being established is saved when its request returns.
            if (self._observed_compaction(thread_id) != observed
                    and getattr(connection, "native_session_id", None) == self.native.get(thread_id)):
                self._persist_session_state(thread_id)
            return
        if params.get("sessionId") != self.native.get(thread_id):
            if "id" in message:
                connection.write({"id": message["id"], "error": {"code": -32602, "message": "Unknown session"}})
            return
        if "id" in message:
            if method == "session/request_permission" and thread_id in self.turns:
                self._permission(thread_id, message)
            else:
                connection.write({"id": message["id"], "error": {"code": -32601, "message": "Unsupported client request"}})
            return
        if method != "session/update":
            return
        update = params.get("update", {})
        kind = update.get("sessionUpdate")
        if kind == "usage_update":
            with self.lock:
                trigger = self.turns.get(thread_id, {}).get("trigger", {})
                if trigger.get("kind") == "contextCompaction" and type(update.get("used")) is int:
                    trigger["contextTokens"] = update["used"]
            self._context_usage(thread_id, update)
            return
        collector = self._replay_collectors.get(thread_id)
        if collector is not None and thread_id not in self.turns:
            collector.observe(update)
            return
        state = self.delivery_turns.get(thread_id)
        if state:
            now = time.monotonic()
            if now - self.last_activity.get(thread_id, -30) >= 15:
                # Liveness is best-effort bookkeeping, not part of receiving
                # provider output. Throttle failed attempts too, so contention
                # cannot make every streamed chunk wait on the same DB lock.
                self.last_activity[thread_id] = now

                def touch_activity():
                    try:
                        self.store.touch(thread_id)
                    except (sqlite3.Error, CoordinationError):
                        logging.getLogger(__name__).warning(
                            "Could not refresh Antigravity activity for %s; continuing provider stream",
                            thread_id, exc_info=True)

                run_or_capture_write(touch_activity, required=False)
        if kind == "config_option_update" and (update.get("models") or not self.catalog_from_models):
            self.catalog = model_catalog(update)
        with self.lock:
            turn = self.turns.get(thread_id)
            if not turn:
                return  # Native replay outside session/load must not duplicate display history.
            activity_changed = True
            if kind in {"agent_message_chunk", "agent_thought_chunk"}:
                content = update.get("content", {})
                if content.get("type") != "text":
                    return
                item_type = "agentMessage" if kind == "agent_message_chunk" else "reasoning"
                item = turn["items"][-1] if turn["items"] else {}
                activity_changed = item_type == "agentMessage" and item.get("type") != item_type
                if item.get("type") != item_type:
                    item = {"id": str(uuid.uuid4()), "type": item_type, **({"text": ""} if item_type == "agentMessage" else {"summary": [""]})}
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
                    item = {"id": item_id, "type": "mcpToolCall", "tool": update.get("title", "Antigravity tool"), "arguments": {}, "status": "inProgress"}
                    turn["items"].append(item)
                if "title" in update:
                    item["tool"] = update["title"][:1000]
                if update.get("name") == "run_command":
                    item["providerToolName"] = "run_command"
                if "rawInput" in update:
                    item["arguments"] = self._bounded(update["rawInput"])
                if "rawOutput" in update or "content" in update:
                    output = update.get("rawOutput")
                    if output is None:
                        output = update.get("content")
                    if output is not None:
                        item["result"] = self._bounded(output)
                if "status" in update:
                    item["providerStatus"] = update["status"]
                provider_status = item.get("providerStatus", "in_progress")
                item["status"] = {"pending": "inProgress", "in_progress": "inProgress"}.get(provider_status, provider_status)
                # History merges item fields, so explicitly clear an earlier
                # uncertainty reason when a late result resolves the outcome.
                item["statusReason"] = None
                # ACP 1.3.0 can report both a successful read and a missing-file
                # error as completed, omitting the result in both cases. Keep
                # the provider status, but do not present that as a known outcome.
                if provider_status == "completed" and (item.get("result") is None or item.get("result") == []):
                    item.update(status="unknown", statusReason="Antigravity reported completion without a tool result.")
                if item.get("providerToolName") == "run_command":
                    # Some versions expose the task receipt itself. A later
                    # terminal update on the same toolCallId settles it.
                    task_id = _background_task_receipt(item.get("result"))
                    if task_id and provider_status in {"in_progress", "pending", "completed"}:
                        item.update(status="inProgress", backgroundTaskId=task_id)
                    elif item["status"] != "inProgress":
                        item.pop("backgroundTaskId", None)
            else:
                return
            if activity_changed:
                turn["backgroundCommandCount"] = _background_command_count(turn["items"])
            background_commands = turn.get("backgroundCommandCount", 0)
            snapshot, turn_id = copy.deepcopy(item), turn["id"]
        # An ACP warning chunk proves transport activity, but may be generated
        # before the agent can receive the input. Leave it unconfirmed.
        if state and (snapshot["type"] == "mcpToolCall" or
                      snapshot["type"] == "agentMessage" and not notice_prefix(snapshot["text"])):
            self._confirm_delivery(thread_id)
        self._emit("item/completed" if snapshot.get("status") in {"completed", "failed", "unknown"} else "item/started",
                   thread_id, turnId=turn_id, item=snapshot, backgroundCommandCount=background_commands)

    @staticmethod
    def _bounded(value):
        encoded = json.dumps(value, ensure_ascii=False)
        return value if len(encoded) <= 64000 else encoded[:64000] + "…"

    def _permission(self, thread_id, message):
        request = message["params"]
        key = f"antigravity:{thread_id}:{message['id']}"
        with self.lock:
            stopping = thread_id in self.update_stopping
            turn_id = self.turns[thread_id]["id"]
            if not stopping:
                self.requests[key] = (thread_id, message["id"], request)
        if stopping:
            connection = self.connections.get(thread_id)
            try:
                if connection:
                    connection.write({"id": message["id"], "error": {
                        "code": -32603, "message": "This turn is stopping for a backend update."}})
            except CoordinationError:
                pass  # The provider is already stopping with its turn.
            return
        self._persist_session_state(thread_id)
        method, params = self._approval_display(thread_id, turn_id, request)
        self.on_event({"id": key, "method": method, "params": params})

    def write(self, message):
        pending = self.requests.get(message.get("id"))
        if not pending:
            raise CoordinationError("This Antigravity request is no longer pending.")
        thread_id, request_id, request = pending
        result, selected = message.get("result", {}), None
        question_id = request.get("toolCall", {}).get("toolCallId", "")
        if question_id.startswith("interaction_") and "answers" in result:
            answers = result["answers"].get(question_id, {}).get("answers", [])
            if len(answers) == 1:
                selected = next((o for o in request["options"] if o["optionId"] == answers[0]), None)
            if not selected:
                raise CoordinationError("Choose one of the options offered by Antigravity.")
        elif result.get("decision") != "cancel":
            kind = {"accept": "allow_once", "acceptForSession": "allow_always", "decline": "reject_once"}.get(result.get("decision"))
            selected = next((o for o in request.get("options", []) if kind and o.get("kind") == kind), None)
            if not selected:
                raise CoordinationError("This decision is not offered by Antigravity.")
        outcome = {"outcome": "selected", "optionId": selected["optionId"]} if selected else {"outcome": "cancelled"}
        if selected is None:
            with self.lock:
                state = self.delivery_turns.get(thread_id)
                if state:
                    state["user_cancel_requested"] = True
        self.connections[thread_id].write({"id": request_id, "result": {"outcome": outcome}})
        with self.lock:
            self.requests.pop(message["id"], None)
        self._persist_session_state(thread_id)

    def close(self):
        self.closed = True
        handover = transport_handover_active(self.store)
        if not handover:
            for thread_id in list(self.turns):
                self._finish(thread_id, "interrupted",
                             termination={"origin": "runtime", "reason": "runtime_closed", "execution": "unknown"})
        for thread_id, connection in list(self.connections.items()):
            connection.close()
        self.connections.clear()
