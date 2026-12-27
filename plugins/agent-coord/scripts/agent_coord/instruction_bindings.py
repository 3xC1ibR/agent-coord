"""Immutable per-thread system instructions and provider primary-agent bindings.

A thread may be created with custom system instructions, a provider-native
primary agent, or both. The selection is validated and hashed before the
provider starts, saved with the thread in one short transaction, and supplied
through the provider's native instruction channel whenever that provider
opens the conversation. The binding never changes after creation.

Only safe summary metadata leaves this module through public projections,
queue payloads and diagnostics. The instruction text is returned only by
explicit detail reads.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import threading

from .store import CoordinationError

COMPOSITION_VERSION = 1
MAXIMUM_INSTRUCTION_BYTES = 32768
AGENT_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
STAGING_RETENTION_SECONDS = 7 * 86400
INSTRUCTION_HEADING = "System instructions for this thread (fixed when the thread was created):"
CLIENTS = ("codex", "claude", "antigravity", "kimi", "muse")

# Provider capability table. A provider is listed as supporting a feature only
# after its native request path was verified end to end. Unsupported features
# are declined before a provider session is created.
CAPABILITIES = {
    "codex": {
        "supports_system_instructions": True,
        "supports_primary_agent": False,
        "mechanism": "developer_instructions",
        "summary": "Codex receives these as developer instructions each time it opens the thread.",
        "primary_agent_note": "Codex has no per-thread primary agent.",
    },
    "claude": {
        "supports_system_instructions": True,
        "supports_primary_agent": True,
        "mechanism": "append_system_prompt_file",
        "summary": "Claude Code appends these to its system prompt each time it opens the thread.",
        "primary_agent_note": "Claude Code agents come from .claude/agents in this folder and in your home folder.",
    },
    "antigravity": {
        "supports_system_instructions": True,
        "supports_primary_agent": True,
        "mechanism": "system_prompt_append",
        "summary": "Antigravity appends these to its system prompt each time it opens the thread.",
        "primary_agent_note": "Antigravity agents come from .agents/agents in this folder and from Ribbon Field's Antigravity profile.",
    },
    "muse": {
        "supports_system_instructions": True,
        "supports_primary_agent": False,
        "mechanism": "developer_prompt",
        "summary": "Muse Code receives these as its developer prompt, after any developer prompt in your Muse settings.",
        "primary_agent_note": "Muse Code has no per-thread primary agent.",
    },
    "kimi": {
        "supports_system_instructions": False,
        "supports_primary_agent": False,
        "mechanism": None,
        "summary": "Kimi Code cannot take per-thread system instructions through its current connection.",
        "primary_agent_note": "Kimi Code cannot select an agent for one thread through its current connection.",
    },
}

# Folder rule files each provider discovers by itself. Reported separately so
# directory rules and thread system instructions stay distinct.
RULE_FILES = {
    "codex": ("AGENTS.override.md", "AGENTS.md"),
    "claude": ("CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md"),
    "antigravity": ("AGENTS.md", "GEMINI.md", ".agents/AGENTS.md", ".agents/GEMINI.md"),
    "muse": ("AGENTS.md",),
    "kimi": ("AGENTS.md", "agents.md", ".kimi-code/AGENTS.md"),
}
RULE_DIRECTORIES = {
    "claude": (".claude/rules",),
    "antigravity": (".agents/rules",),
}


def capability(client: str) -> dict:
    if client not in CAPABILITIES:
        raise CoordinationError("Choose Codex, Claude Code, Google Antigravity, Kimi Code, or Muse Code as the session provider.")
    return dict(CAPABILITIES[client])


@dataclass(frozen=True)
class PreparedBinding:
    """A validated binding, prepared outside any database writer scope."""

    client: str
    text: str | None
    content_digest: str | None
    character_count: int
    byte_count: int
    primary_agent: str | None
    agent_fingerprint: str | None
    mechanism: str
    revision: str

    def summary(self) -> dict:
        return {
            "has_system_instructions": self.text is not None,
            "system_instructions_characters": self.character_count,
            "system_instructions_bytes": self.byte_count,
            "primary_agent": self.primary_agent,
            "revision": self.revision,
            "mechanism": self.mechanism,
        }


@dataclass(frozen=True)
class InstructionBinding(PreparedBinding):
    thread_id: str = ""
    created_at: float = 0.0


def content_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_text(value, *, verbatim=False) -> str | None:
    """Return bounded instruction text, or None when no instructions were given."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise CoordinationError("System instructions must be text.")
    text = value if verbatim else value.replace("\r\n", "\n").strip()
    if not text.strip():
        return None
    if "\x00" in text:
        raise CoordinationError("System instructions cannot contain NUL characters.")
    size = len(text.encode("utf-8"))
    if size > MAXIMUM_INSTRUCTION_BYTES:
        raise CoordinationError(
            f"System instructions are {size:,} bytes. Keep them under {MAXIMUM_INSTRUCTION_BYTES:,} bytes.")
    return text


def read_instruction_file(path) -> str:
    """Read a local instruction file for the CLI; never used for HTTP clients."""
    if not isinstance(path, str) or not path:
        raise CoordinationError("Choose a system instructions file.")
    candidate = Path(path).expanduser()
    try:
        if not candidate.is_file():
            raise CoordinationError("The system instructions file does not exist or is not a regular file.")
        with candidate.open("rb") as stream:
            content = stream.read(MAXIMUM_INSTRUCTION_BYTES + 1)
    except OSError as exc:
        raise CoordinationError(f"Cannot read the system instructions file: {exc.strerror or exc}.") from exc
    if len(content) > MAXIMUM_INSTRUCTION_BYTES:
        raise CoordinationError(f"System instructions must be under {MAXIMUM_INSTRUCTION_BYTES:,} bytes.")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CoordinationError("The system instructions file must be UTF-8 text.") from exc


def _revision(client, digest, agent, fingerprint) -> str:
    material = "\n".join((str(COMPOSITION_VERSION), client, digest or "", agent or "", fingerprint or ""))
    return "r1-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def _frontmatter(content: str) -> dict:
    if not content.startswith("---"):
        return {}
    end = content.find("\n---", 3)
    if end < 0:
        return {}
    fields = {}
    for line in content[3:end].splitlines():
        if ":" in line and not line.startswith((" ", "\t")):
            key, value = line.split(":", 1)
            fields[key.strip()] = value.strip().strip("'\"")
    return fields


def _project_roots(cwd: Path) -> list[Path]:
    """Directories from the working directory up to its repository root."""
    roots = []
    current = cwd
    while True:
        roots.append(current)
        if (current / ".git").exists() or current.parent == current or current == Path.home():
            break
        current = current.parent
    return roots


def _agent_directories(client: str, cwd: Path, store=None) -> list[tuple[str, Path]]:
    if client == "claude":
        home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
        project = [("project", root / ".claude" / "agents") for root in _project_roots(cwd)]
        return project + [("personal", home / "agents")]
    if client == "antigravity":
        # agy acp resolves workspace agents from the session folder up to the
        # repository root, then the --gemini-dir profile Ribbon Field supplies.
        project = [("project", root / ".agents" / "agents") for root in _project_roots(cwd)]
        if store is not None:
            from .antigravity_setup import provider_directory
            project.append(("personal", provider_directory(store) / "profile" / "config" / "agents"))
        return project
    return []


def _agent_files(client: str, directory: Path) -> list[Path]:
    entries = sorted(directory.glob("*.md"))
    if client == "antigravity":
        entries += sorted(directory.glob("*/agent.md"))
    return entries


def discover_primary_agents(client: str, cwd: str, store=None) -> list[dict]:
    """List provider-native primary agents visible from ``cwd``.

    Project definitions shadow personal ones with the same name, matching the
    provider's own precedence.
    """
    if not capability(client)["supports_primary_agent"]:
        return []
    agents: dict[str, dict] = {}
    for scope, directory in _agent_directories(client, Path(cwd), store):
        try:
            entries = _agent_files(client, directory)
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_file() or entry.stat().st_size > 262144:
                    continue
                content = entry.read_bytes()
            except OSError:
                continue
            fields = _frontmatter(content.decode("utf-8", "replace"))
            if client == "antigravity" and (not fields.get("name") or not fields.get("description")
                                            or fields.get("mainAgent", "").lower() == "false"):
                continue  # agy offers only named, described main agents.
            name = fields.get("name") or entry.stem
            if not AGENT_NAME_PATTERN.match(name) or name in agents:
                continue
            agents[name] = {
                "name": name,
                "description": (fields.get("description") or "")[:300],
                "scope": scope,
                "fingerprint": hashlib.sha256(content).hexdigest(),
                "model": fields.get("model") or None,
            }
    return sorted(agents.values(), key=lambda agent: agent["name"].lower())


def rule_files(client: str, cwd: str) -> list[dict]:
    """Report folder rule files the provider is expected to discover itself."""
    directory = Path(cwd)
    roots = list(reversed(_project_roots(directory)))
    base = roots[0]
    found = []
    for root in roots:
        for name in RULE_FILES.get(client, ()):
            path = root / name
            if path.is_file():
                found.append({"path": str(path.relative_to(base)) if path.is_relative_to(base) else str(path),
                              "kind": "file"})
        for name in RULE_DIRECTORIES.get(client, ()):
            folder = root / name
            if folder.is_dir():
                for entry in sorted(folder.glob("*.md"))[:50]:
                    found.append({"path": str(entry.relative_to(base)), "kind": "rule"})
    return found


def roles(client: str, cwd: str, store=None) -> dict:
    """Describe what a new thread for ``client`` in ``cwd`` can be bound to."""
    selected = capability(client)
    return {
        "client": client,
        "cwd": cwd,
        "supports_system_instructions": selected["supports_system_instructions"],
        "supports_verbatim_instructions": selected["supports_system_instructions"],
        "supports_linked_instruction_files": True,
        "supports_primary_agent": selected["supports_primary_agent"],
        "mechanism": selected["mechanism"],
        "summary": selected["summary"],
        "primary_agent_note": selected["primary_agent_note"],
        "maximum_bytes": MAXIMUM_INSTRUCTION_BYTES,
        "primary_agents": [{key: agent[key] for key in ("name", "description", "scope", "model")}
                           for agent in discover_primary_agents(client, cwd, store)],
        "rule_files": rule_files(client, cwd),
    }


def prepare(client: str, cwd: str, *, system_instructions=None, primary_agent=None, store=None,
            verbatim=False) -> PreparedBinding | None:
    """Validate a requested binding before any provider session starts."""
    # The editor imports file contents, never a path. Preserve line endings and
    # indentation for snapshots while retaining normalization for typed strings.
    if isinstance(system_instructions, dict) and set(system_instructions) == {"verbatim"}:
        system_instructions = system_instructions["verbatim"]
        if not isinstance(system_instructions, str):
            raise CoordinationError("System instructions must be text.")
        verbatim = True
    text = normalize_text(system_instructions, verbatim=verbatim)
    if primary_agent is not None and not isinstance(primary_agent, str):
        raise CoordinationError("Primary agent must be a name.")
    agent = (primary_agent or "").strip() or None
    if text is None and agent is None:
        return None
    selected = capability(client)
    provider = {"codex": "Codex", "claude": "Claude Code", "antigravity": "Google Antigravity",
                "kimi": "Kimi Code", "muse": "Muse Code"}[client]
    if text is not None and not selected["supports_system_instructions"]:
        raise CoordinationError(f"{provider} does not support thread system instructions. "
                                "Choose another provider or remove the instructions.")
    fingerprint = None
    if agent is not None:
        if not selected["supports_primary_agent"]:
            raise CoordinationError(f"{provider} does not support a primary agent. "
                                    "Choose another provider or remove the agent.")
        if not AGENT_NAME_PATTERN.match(agent):
            raise CoordinationError("Primary agent names use letters, digits, dots, dashes and underscores.")
        match = next((item for item in discover_primary_agents(client, cwd, store) if item["name"] == agent), None)
        if match is None:
            raise CoordinationError(f"No {provider} agent named {agent} is available in this folder.")
        fingerprint = match["fingerprint"]
    digest = content_digest(text) if text is not None else None
    return PreparedBinding(
        client=client, text=text, content_digest=digest,
        character_count=len(text) if text is not None else 0,
        byte_count=len(text.encode("utf-8")) if text is not None else 0,
        primary_agent=agent, agent_fingerprint=fingerprint,
        mechanism=selected["mechanism"] if text is not None else "primary_agent",
        revision=_revision(client, digest, agent, fingerprint),
    )


def verify_primary_agent(binding, cwd: str, store=None) -> None:
    """Refuse to open a thread whose pinned primary agent changed or vanished."""
    if binding is None or binding.primary_agent is None:
        return
    match = next((item for item in discover_primary_agents(binding.client, cwd, store)
                  if item["name"] == binding.primary_agent), None)
    if match is None:
        raise CoordinationError(
            f"The primary agent {binding.primary_agent} is no longer available in this folder. "
            "Restore its definition, or start a new thread with these instructions.")
    if match["fingerprint"] != binding.agent_fingerprint:
        raise CoordinationError(
            f"The definition of primary agent {binding.primary_agent} changed after this thread was created. "
            "Restore it, or start a new thread with these instructions.")


def verify_move(binding, directory: str, store=None) -> None:
    """Block a directory change that would switch or invalidate a pinned primary agent."""
    if binding is None or binding.primary_agent is None:
        return
    match = next((item for item in discover_primary_agents(binding.client, directory, store)
                  if item["name"] == binding.primary_agent), None)
    if match is None or match["fingerprint"] != binding.agent_fingerprint:
        raise CoordinationError(
            f"This thread uses the primary agent {binding.primary_agent}, which is defined differently "
            "or missing in the destination folder. Start a new thread there instead.")


# Storage -----------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS thread_instruction_bindings (
    thread_id TEXT PRIMARY KEY,
    client TEXT NOT NULL,
    revision TEXT NOT NULL,
    composition_version INTEGER NOT NULL,
    mechanism TEXT NOT NULL,
    content_digest TEXT,
    character_count INTEGER NOT NULL DEFAULT 0,
    byte_count INTEGER NOT NULL DEFAULT 0,
    instruction_text TEXT,
    primary_agent TEXT,
    agent_fingerprint TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS instruction_staging (
    content_digest TEXT PRIMARY KEY,
    instruction_text TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""

_cache: dict[tuple[str, str], InstructionBinding | None] = {}
_cache_lock = threading.Lock()
_schema_ready: set[str] = set()


def _key(store, thread_id):
    return (str(store.database_path), thread_id)


def ensure_schema(connection) -> None:
    connection.executescript(SCHEMA)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(browser_sessions)")}
    if columns and "instruction_revision" not in columns:
        connection.execute("ALTER TABLE browser_sessions ADD COLUMN instruction_revision TEXT")


def _remember(store, thread_id, binding):
    with _cache_lock:
        _cache[_key(store, thread_id)] = binding


def forget(store=None) -> None:
    """Clear the process cache (tests and database replacement)."""
    with _cache_lock:
        if store is None:
            _cache.clear()
        else:
            prefix = str(store.database_path)
            for key in [key for key in _cache if key[0] == prefix]:
                _cache.pop(key, None)


def insert(connection, store, thread_id: str, prepared: PreparedBinding | None, now: float) -> None:
    """Save the binding inside the caller's session-creation transaction."""
    if prepared is None:
        _remember(store, thread_id, None)
        return
    connection.execute(
        """INSERT INTO thread_instruction_bindings (thread_id, client, revision, composition_version, mechanism,
               content_digest, character_count, byte_count, instruction_text, primary_agent, agent_fingerprint, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (thread_id, prepared.client, prepared.revision, COMPOSITION_VERSION, prepared.mechanism,
         prepared.content_digest, prepared.character_count, prepared.byte_count, prepared.text,
         prepared.primary_agent, prepared.agent_fingerprint, now))
    connection.execute("UPDATE browser_sessions SET instruction_revision = ? WHERE thread_id = ?",
                       (prepared.revision, thread_id))
    _remember(store, thread_id, InstructionBinding(**prepared.__dict__, thread_id=thread_id, created_at=now))


def _from_row(row) -> InstructionBinding:
    return InstructionBinding(
        client=row["client"], text=row["instruction_text"], content_digest=row["content_digest"],
        character_count=row["character_count"], byte_count=row["byte_count"],
        primary_agent=row["primary_agent"], agent_fingerprint=row["agent_fingerprint"],
        mechanism=row["mechanism"], revision=row["revision"], thread_id=row["thread_id"],
        created_at=row["created_at"])


def load(store, thread_id: str | None, *, connection=None) -> InstructionBinding | None:
    """Return the immutable binding for a thread, reading storage at most once per process."""
    if not thread_id:
        return None
    key = _key(store, thread_id)
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    row = None
    try:
        if connection is not None:
            row = _select(connection, thread_id)
        else:
            with store.reading(), store._connection() as db:
                row = _select(db, thread_id)
    except Exception as exc:  # A missing table means an unbound legacy database.
        if "no such table" not in str(exc):
            raise
    binding = _from_row(row) if row is not None else None
    with _cache_lock:
        # A creation that completed meanwhile wins over an earlier miss.
        return _cache.setdefault(key, binding)


def _select(db, thread_id):
    return db.execute("SELECT * FROM thread_instruction_bindings WHERE thread_id = ?", (thread_id,)).fetchone()


def copy_to_fork(connection, store, source_thread_id: str, child_thread_id: str, now: float) -> None:
    """Give an eligible native fork the parent's immutable binding."""
    binding = load(store, source_thread_id, connection=connection)
    if binding is None:
        _remember(store, child_thread_id, None)
        return
    prepared = PreparedBinding(**{key: getattr(binding, key) for key in PreparedBinding.__dataclass_fields__})
    insert(connection, store, child_thread_id, prepared, now)


def summary(binding) -> dict | None:
    return binding.summary() if binding is not None else None


def detail(store, thread_id: str) -> dict | None:
    """Summary plus the pinned text, for authenticated single-thread reads only."""
    binding = load(store, thread_id)
    if binding is None:
        return None
    return {**binding.summary(), "system_instructions": binding.text}


def compose(store, thread_id: str | None, binding=None) -> str:
    """Ribbon Field's coordination prefix followed by the thread's pinned instructions."""
    prefix = store.threads.instructions(thread_id)
    binding = binding if binding is not None else load(store, thread_id)
    if binding is None or binding.text is None:
        return prefix
    return prefix + "\n\n" + INSTRUCTION_HEADING + "\n" + binding.text


def contains_thread_instructions(text) -> bool:
    """Whether composed provider text carries a thread's private instructions."""
    return isinstance(text, str) and ("\n" + INSTRUCTION_HEADING + "\n") in text


# CLI staging -------------------------------------------------------------

def stage(store, text: str) -> dict:
    """Hold CLI-supplied text privately so queue payloads carry only its digest."""
    import time
    digest = content_digest(text)
    now = time.time()
    with store.database_operation("instruction_bindings.stage"), store._connection() as db:
        db.executescript(SCHEMA)
        db.execute("DELETE FROM instruction_staging WHERE created_at < ?", (now - STAGING_RETENTION_SECONDS,))
        db.execute("""INSERT INTO instruction_staging (content_digest, instruction_text, created_at) VALUES (?, ?, ?)
                      ON CONFLICT(content_digest) DO UPDATE SET created_at = excluded.created_at""",
                   (digest, text, now))
    return {"system_instructions_digest": digest,
            "system_instructions_characters": len(text),
            "system_instructions_bytes": len(text.encode("utf-8"))}


def staged_text(store, digest: str) -> str:
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise CoordinationError("Invalid system instructions reference.")
    with store.reading(), store._connection() as db:
        try:
            row = db.execute("SELECT instruction_text FROM instruction_staging WHERE content_digest = ?",
                             (digest,)).fetchone()
        except Exception as exc:
            if "no such table" not in str(exc):
                raise
            row = None
    if row is None or content_digest(row[0]) != digest:
        raise CoordinationError("The staged system instructions are no longer available. Create the thread again.")
    return row[0]
