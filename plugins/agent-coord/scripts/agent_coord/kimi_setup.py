"""Discover Kimi Code CLI and register hooks limited to app-owned processes."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import tempfile
import threading

from .context import cli_path, installed_command
from .kimi_config import kimi_home, read_config, revision, tomllib
from .store import CoordinationError

START = "# BEGIN RIBBON FIELD KIMI HOOKS"
END = "# END RIBBON FIELD KIMI HOOKS"
CONFIG_LOCK = threading.Lock()
INSTALL = "Install Kimi Code CLI (brew install kimi-code or npm install -g @moonshot-ai/kimi-code), then run kimi login."


def resolve_runtime():
    configured = os.environ.get("AGENT_COORD_KIMI_BIN")
    candidates = ([configured] if configured else [shutil.which("kimi"),
        str(Path.home() / ".kimi-code/bin/kimi"),
        str(Path.home() / ".local/bin/kimi"), "/opt/homebrew/bin/kimi", "/usr/local/bin/kimi"])
    for index, candidate in enumerate(candidates):
        if candidate:
            path = Path(candidate).expanduser()
            if path.is_file() and os.access(path, os.X_OK):
                return str(path.absolute())
    raise CoordinationError("Kimi Code CLI is unavailable. " + INSTALL +
                            " Set AGENT_COORD_KIMI_BIN to its executable if needed.")


def acp_command():
    runtime = Path(resolve_runtime())
    base = Path.home() / ".local/share/agent-coord/kimi-acp"
    try:
        with (base / "installed.json").open() as source:
            info = json.loads(source.read(8192))
        root = Path(info["engine"])
        if (info["cli"] == list(revision(runtime)) and info["version"] == "2.7.3"
                and root.parent.parent == base and root.name == "engine"
                and re.fullmatch("[a-f0-9]{64}", root.parent.name)):
            node = root / "build-tools/node_modules/node/bin/node"
            entry = root / "packages/acp-server/ribbon-field-acp.ts"
            if node.is_file() and entry.is_file():
                return [str(node), "--import", (root / "node_modules/tsx/dist/loader.mjs").as_uri(),
                        "--import", (root / "build/register-raw-text-loader.mjs").as_uri(), str(entry)], {
                    "TSX_TSCONFIG_PATH": str(root / "tsconfig.base.json")}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return [str(runtime), "acp"], {}


EVENTS = ("UserPromptSubmit", "PreToolUse", "PostToolUse")
CONDITION = 'if [ "$AGENT_COORD_CLIENT" = kimi ] && [ -n "$AGENT_COORD_SESSION_ID" ]; then '


def _managed(rule):
    if (not isinstance(rule, dict) or set(rule) != {"event", "command", "timeout"}
            or rule["event"] not in EVENTS or rule["timeout"] != 10 or not isinstance(rule["command"], str)):
        return False
    command = rule["command"]
    if not command.startswith(CONDITION) or not command.endswith("; fi"):
        return False
    invocation = command[len(CONDITION):-4]
    try:
        arguments = shlex.split(invocation)
    except ValueError:
        return False
    if len(arguments) != 2 or shlex.join(arguments) != invocation:
        return False
    interpreter, hook = map(Path, arguments)
    return bool(interpreter.is_absolute() and re.fullmatch(r"python(?:3(?:\.\d+)?)?", interpreter.name)
                and hook.is_absolute() and hook.name == "agent-coord-hook" and
                (hook.parts[-3:-1] == ("agent-coord", "scripts")
                 or hook.parts[-2] == "scripts" and "agent-coord" in hook.parts
                 or hook.parts[-4:-1] == ("Contents", "Resources", "backend")
                 or hook.parts[-2] == "backend" and "payloads" in hook.parts))


def _configuration(original, config, command):
    newline = "\r\n" if "\r\n" in original else "\n"
    rules = [{"event": event, "command": command, "timeout": 10} for event in EVENTS]
    lines = [START]
    for rule in rules:
        lines.extend(["[[hooks]]", *(f"{k} = {json.dumps(v)}" for k, v in rule.items()), ""])
    block = newline.join([*lines, END, ""])
    hooks = config.get("hooks", [])
    if not isinstance(hooks, list):
        raise CoordinationError("Kimi hooks must be a TOML array of tables.")
    managed = [rule for rule in hooks if _managed(rule)]
    if original.count(START) == original.count(END) == 1 and block in original and managed == rules:
        return original

    # An apparent table or marker inside a multiline string cannot have a
    # complete TOML document before it. Limit source-location work explicitly.
    candidates = list(re.finditer(r"(?m)^[ \t]*(?:\[\[hooks\]\][ \t]*(?:#[^\r\n]*)?|"
                                  + re.escape(START) + "|" + re.escape(END) + r")[ \t]*\r?$", original))
    if len(candidates) > 256:
        raise CoordinationError("Kimi hook configuration exceeds the supported number of entries.")
    edits, markers = [], []
    for index, candidate in enumerate(candidates):
        try:
            tomllib.loads(original[:candidate.start()])
        except ValueError:
            continue
        start = candidate.start()
        line = candidate.group().strip()
        stop = original.find("\n", candidate.end())
        pos = len(original) if stop == -1 else stop + 1
        if line in {START, END}:
            markers.append(line)
            edits.append((start, pos, ""))
            continue
        next_header = candidates[index + 1].start() if index + 1 < len(candidates) else len(original)
        body = re.match(r"(?:(?:[ \t]*(?:#[^\n]*)?\r?\n)|(?:[ \t]*(?:event|command|timeout)[ \t]*=[^\n]*(?:\n|$)))*", original[pos:next_header])
        end = pos + body.end()
        try:
            rule = tomllib.loads(original[start:end])["hooks"][0]
        except ValueError:
            continue
        if not _managed(rule) or rule not in managed:
            continue
        # Retain comments, including end-of-line comments on removed settings.
        retained = []
        for source_line in original[start:end].splitlines(keepends=True):
            stripped = source_line.lstrip()
            if not stripped.strip() or stripped.startswith("#"):
                retained.append(source_line)
                continue
            for comment in re.finditer("#", source_line):
                try:
                    tomllib.loads(source_line[:comment.start()])
                except ValueError:
                    continue
                retained.append(source_line[comment.start():])
                break
        edits.append((start, end, "".join(retained)))
    # Earlier installers could duplicate the opening marker while removing an
    # adjacent orphan rule. Only the exact reserved marker lines are removed.
    if markers and not (markers[-1] == END and markers[:-1] and all(marker == START for marker in markers[:-1])):
        raise CoordinationError("Cannot update the Ribbon Field hook block. Repair its markers first.")
    updated = original
    for start, end, replacement in reversed(edits):
        updated = updated[:start] + replacement + updated[end:]
    updated += (newline if updated and not updated.endswith(newline) else "") + block
    expected = {**config, "hooks": [rule for rule in hooks if not _managed(rule)] + rules}
    if tomllib.loads(updated) != expected:
        raise CoordinationError("Cannot migrate Kimi hooks while preserving the existing configuration.")
    return updated


def ensure_hooks():
    """Install one managed entry per event while preserving other TOML source."""
    import fcntl
    python, hook = installed_command(cli_path().with_name("agent-coord-hook"))
    command = CONDITION + shlex.join([str(python), str(hook)]) + "; fi"
    path = (kimi_home() / "config.toml").resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_LOCK, (path.parent / ".ribbon-field-hooks.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        original, config = read_config(path)
        updated = _configuration(original, config, command)
        if updated == original:
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as output:
                temporary = Path(output.name)
                output.write(updated.encode("utf-8"))
                output.flush()
                os.fchmod(output.fileno(), path.stat().st_mode & 0o777 if path.exists() else 0o600)
                os.fsync(output.fileno())
            if read_config(path)[0] != original:
                raise CoordinationError("Kimi configuration changed during hook setup. Try again.")
            os.replace(temporary, path)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)
