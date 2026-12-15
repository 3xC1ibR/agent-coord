"""Caller context and executable discovery shared by the CLI and launchers."""
from __future__ import annotations

import json
import os
from pathlib import Path
try:
    import pwd
except ImportError:  # pragma: no cover - non-POSIX
    pwd = None
import shlex
import shutil
import tempfile
from contextvars import ContextVar
from contextlib import contextmanager
import sys


# A shared app-server can issue MCP calls for several sessions in one process.
# Never publish request identity through process-wide environment variables.
request_session: ContextVar[str | None] = ContextVar("agent_coord_request_session", default=None)


def cli_path() -> Path:
    return Path(__file__).resolve().parents[1] / "agent-coord"


def current_username() -> str | None:
    """Return the current process UID's account name, if available."""
    if pwd is None or not hasattr(os, "getuid"):
        return None
    try:
        name = pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):
        return None
    return name if isinstance(name, str) and name.strip() else None


def normalize_user_environment(environment):
    """Ensure USER and LOGNAME reflect the current UID when missing or mismatched."""
    username = current_username()
    if not username:
        return environment
    uid = os.getuid() if hasattr(os, "getuid") else 0
    for key in ("USER", "LOGNAME"):
        current = environment.get(key)
        if not isinstance(current, str) or not current.strip() or (uid != 0 and current.strip() == "root"):
            environment[key] = username
    return environment


request_environment: ContextVar[dict | None] = ContextVar("agent_coord_request_environment", default=None)
request_directory: ContextVar[str | None] = ContextVar("agent_coord_request_directory", default=None)
request_input: ContextVar[str | None] = ContextVar("agent_coord_request_input", default=None)
request_ownership: ContextVar[frozenset[tuple[int, str]]] = ContextVar("agent_coord_request_ownership", default=frozenset())


def caller_environment():
    selected = request_environment.get()
    return os.environ if selected is None else selected


def caller_directory():
    return request_directory.get() or os.getcwd()


def read_input(limit=-1):
    value = request_input.get()
    if value is None:
        return sys.stdin.read(limit)
    return value if limit < 0 else value[:limit]


@contextmanager
def client_context(*, environment, directory, session=None, input_text=None):
    tokens = [(request_environment, request_environment.set(environment)),
              (request_directory, request_directory.set(directory)),
              (request_session, request_session.set(session)),
              (request_input, request_input.set(input_text))]
    try:
        yield
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


def caller_session() -> str | None:
    environment = caller_environment()
    return request_session.get() or environment.get("AGENT_COORD_SESSION_ID") or environment.get("CODEX_THREAD_ID") or None


def bind_caller(explicit=None, *, require_context=False):
    """Bind a client action's actor; target/recipient IDs are not actors.

    CLI administration without a provider context may name an actor explicitly.
    Shared MCP servers must have request metadata or a bound environment: an
    argument copied from conversation history cannot establish their caller.
    """
    from .store import CoordinationError

    identity = caller_session()
    if explicit is not None and (not isinstance(explicit, str) or not explicit.strip()):
        raise CoordinationError("Caller session ID must be a nonempty string.")
    if not identity and require_context:
        raise CoordinationError(
            "No caller session is bound to this MCP request. Use the agent-coord CLI "
            "from your current tool shell, which inherits the executing thread identity; "
            "do not supply an ID copied from conversation history."
        )
    if identity and explicit is not None and explicit != identity:
        raise CoordinationError(
            f"Caller identity mismatch: this action belongs to executing thread {identity}, "
            f"not {explicit}. Omit the caller ID or use {identity}. "
            "A fork must not reuse its parent's identity."
        )
    return identity or explicit


def client_environment(environment, database_path, client, *, session_id=None):
    env = dict(environment)
    # A child must never inherit the parent's identity or Claude shell exports.
    for key in ("AGENT_COORD_SESSION_ID", "CODEX_THREAD_ID", "CLAUDE_ENV_FILE", "AGENT_COORD_APP_PROMPT"):
        env.pop(key, None)
    normalize_user_environment(env)
    env.update(AGENT_COORD_DB=str(database_path), AGENT_COORD_CLIENT=client)
    env["PATH"] = str(cli_path().parent) + os.pathsep + env.get("PATH", os.defpath)
    if session_id:
        env["AGENT_COORD_SESSION_ID"] = session_id
    return env


def command_prefix(database_path) -> str:
    from .store import default_database_path

    command = "agent-coord" if shutil.which("agent-coord") else shlex.quote(str(cli_path()))
    if Path(database_path).resolve() != default_database_path().resolve():
        command += " --db " + shlex.quote(str(database_path))
    return command


def coordination_bootstrap(store, session_id, *, caller_context=True, command=None, skill_path=None,
                           include_thread_instructions: bool = True, provider_guidance=""):
    """Render the registered identity and nondefault state once per native session."""
    session = store.get_session(session_id)
    command = command or command_prefix(store.database_path)

    skill = Path(skill_path) if skill_path is not None else cli_path().parent.parent / "skills/agent-coordination/SKILL.md"
    parts = [f"This session is registered with agent-coord as {session_id}."]
    if include_thread_instructions:
        parts.append(store.threads.instructions())
    if not caller_context and not caller_session():
        parts.append(f"In an unbound shell supply --session-id {shlex.quote(session_id)} or --from-session {shlex.quote(session_id)} as the command requires.")
    if command != "agent-coord":
        parts.append(f"Coordination command: {command}")
    parts.append(f"Read applicable AGENTS.md before implementation. For coordination, handoffs and OpenUI, read {skill}.")
    if provider_guidance:
        parts.append(provider_guidance)
    state = {key: session[key] for key, default in (
        ("write_scope", []), ("lease_mode", "write"), ("activity", "idle"), ("scope_required", False)
    ) if session[key] != default}
    if state:
        parts.append("Current coordination state: " + json.dumps(state, sort_keys=True))

    snapshot = store.threads.context_snapshot(session_id)
    # The tool shell supplies its working directory. Keep distinct project
    # placement, user-owned fields, checkpoints, links and fork provenance.
    if snapshot["project"] == snapshot["workspace"]:
        snapshot.pop("project")
    snapshot.pop("workspace")
    if snapshot["attention"] == "now":
        snapshot.pop("attention")
    if snapshot["title_source"] == "auto":
        # An automatic title repeats the prompt or a placeholder. Keep its
        # source so the agent knows the thread still needs a name.
        snapshot.pop("title")
    saved = {key: value for key, value in snapshot.items() if value is not None and value != []}
    # The trailing JSON object delimits startup text in ACP native replay.
    parts.append("Thread context (saved data): " + json.dumps(saved, sort_keys=True))
    return "\n".join(parts)


def persist_claude_environment(database_path, session_id) -> bool:
    """SessionStart exports used by Claude's subsequent Bash commands."""
    destination = caller_environment().get("CLAUDE_ENV_FILE")
    if not destination:
        return False
    with open(destination, "a", encoding="utf-8") as output:
        output.write("\nexport AGENT_COORD_SESSION_ID=" + shlex.quote(session_id) + "\n")
        output.write("export AGENT_COORD_DB=" + shlex.quote(str(database_path)) + "\n")
        output.write("export PATH=" + shlex.quote(str(cli_path().parent)) + ':"$PATH"\n')
    return True


def installed_command(source):
    """Select executable and interpreter retained independently of build checkouts."""
    from .store import CoordinationError

    source = source.resolve()
    if not source.is_file() or not os.access(source, os.X_OK):
        raise CoordinationError(f"Ribbon Field's Kimi hook is missing or not executable: {source}")
    transient = ".worktrees" in source.parts or "payloads" in source.parts
    if transient:
        for applications in (Path.home() / "Applications", Path("/Applications")):
            resources = applications / "Ribbon Field.app/Contents/Resources"
            target = resources / "backend" / source.name
            if not target.is_file():
                continue
            from .desktop_runtime import payload_command
            interpreter = Path(payload_command(resources)[0])
            if (".worktrees" not in target.resolve().parts and ".worktrees" not in interpreter.resolve().parts
                    and os.access(target, os.X_OK) and os.access(interpreter, os.X_OK)):
                return interpreter.absolute(), target.absolute()
        stable = Path.home() / ".local/share/agent-coord/current/scripts" / source.name
        if not stable.is_file() or ".worktrees" in stable.resolve().parts or not os.access(stable, os.X_OK):
            raise CoordinationError("Install Ribbon Field or a persistent Agent Coord plugin before registering the Kimi hook.")
        source = stable
    python = Path(sys.executable)
    if ".worktrees" in python.resolve().parts or not os.access(python, os.X_OK):
        raise CoordinationError("Install a persistent Python interpreter before registering the Kimi hook.")
    return python, source


def install_cli(bin_dir: str | None = None) -> dict:
    """Install a stable executable; rerunning after plugin refresh retargets it."""
    from .store import CoordinationError

    directory = Path(bin_dir).expanduser() if bin_dir else Path.home() / ".local/bin"
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    _, executable = installed_command(cli_path())
    target = directory / "agent-coord"
    marker = "# Agent Coord managed launcher\n"
    if target.exists() or target.is_symlink():
        if target.is_symlink() or not target.is_file() or marker not in target.read_text(encoding="utf-8"):
            raise CoordinationError(f"Refusing to replace an unmanaged executable: {target}")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as output:
            temporary = Path(output.name)
            output.write("#!/bin/sh\n" + marker + "exec " + shlex.quote(str(executable)) + ' "$@"\n')
        temporary.chmod(0o755)
        os.replace(temporary, target)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
    return {"status": "installed", "path": str(target), "target": str(executable),
            "on_path": str(directory) in os.environ.get("PATH", "").split(os.pathsep)}
