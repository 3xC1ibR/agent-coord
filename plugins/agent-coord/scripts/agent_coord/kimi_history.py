"""Read-only discovery and bounded history projection for native Kimi sessions."""
from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import re

from .acp import strip_coordination_preamble
from .kimi_config import kimi_home, revision
from .kimi_usage import WIRE_VERSIONS
from .store import CoordinationError

PREFIX = "kimi-native-"
MAX_INDEX = 8 * 1024 * 1024
MAX_STATE = 1024 * 1024
MAX_WIRE = 64 * 1024 * 1024
MAX_LINE = 8 * 1024 * 1024


@lru_cache(maxsize=2)
def _index(path, identity):
    if identity[-1] is None:
        return {}
    result = {}
    with path.open("rb") as src:
        if os.fstat(src.fileno()).st_size > MAX_INDEX:
            raise ValueError("Kimi session index exceeds the supported size")
        for line in src:
            if not line.endswith(b"\n"):
                break
            if len(line) > 16384:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            native = entry.get("sessionId") if isinstance(entry, dict) else None
            if not isinstance(native, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", native):
                continue
            if entry.get("deleted") is True:
                result.pop(native, None)
                continue
            directory, cwd = entry.get("sessionDir"), entry.get("workDir")
            if not isinstance(directory, str) or not isinstance(cwd, str) or not Path(cwd).is_absolute():
                continue
            supplied = Path(directory)
            if not supplied.is_absolute() or supplied.name != native or supplied.parent.parent.name != "sessions":
                continue
            candidate = path.parent / "sessions" / supplied.parent.name / native
            result.setdefault(native, set()).add((candidate, cwd))
            if len(result) > 16384:
                raise ValueError("Kimi session index exceeds the supported entry count")
    return result


@lru_cache(maxsize=512)
def _state(path, identity):
    if path.resolve() != path:
        return None
    with path.open("rb") as src:
        raw = src.read(MAX_STATE + 1)
    if len(raw) > MAX_STATE:
        return None
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("version") != 2 or data.get("id") != path.parent.name:
        return None
    return {k: data.get(k) for k in ("id", "cwd", "title", "archived", "createdAt", "updatedAt")}


def external_sessions(mapped, *, archived=None, native_id=None, allows_workspace=lambda _: True):
    home = kimi_home()
    path = home / "session_index.jsonl"
    if path.is_symlink():
        return []
    try:
        entries = _index(path, revision(path))
    except (OSError, ValueError):
        return []
    selected = [(native_id, entries.get(native_id, set()))] if native_id else entries.items()
    rows = []
    for native, candidates in selected:
        if native in mapped:
            continue
        matches = []
        for directory, cwd in candidates:
            state_path = directory / "state.json"
            try:
                state = _state(state_path, revision(state_path))
                if state and state["cwd"] == cwd:
                    matches.append((state, directory))
            except (ValueError, OSError):
                continue
        if len(matches) != 1:
            continue
        state, directory = matches[0]
        if not allows_workspace(state["cwd"]):
            continue
        closed = bool(state["archived"])
        if archived is not None and closed != archived:
            continue
        locked = (home / "locks/sessions" / (native + ".lock")).exists()
        title = state.get("title")
        rows.append({"thread_id": PREFIX + native, "client": "kimi", "cwd": state["cwd"], "project_cwd": state["cwd"],
                     "title": title[:200] if isinstance(title, str) and title else "Kimi session",
                     "status": "running" if locked else "saved", "browser_session": False,
                     "attention": "archived" if closed else "now", "needs_attention": False, "snoozed": False,
                     "created_at": _seconds(state.get("createdAt")), "updated_at": _seconds(state.get("updatedAt")),
                     "can_read_history": True, "can_resume": not closed and not locked, "can_fork": False,
                     "can_steer": False, "response_state": "idle", "native_id": native})
    return rows


def _seconds(value):
    return value / 1000 if type(value) is int and value >= 0 else None


def _text(parts):
    if isinstance(parts, str):
        return parts
    return "\n".join(p["text"] for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)
                     and p.get("type") == "text") if isinstance(parts, list) else ""


def read_external(row):
    path = kimi_home() / "session_index.jsonl"
    matches = _index(path, revision(path)).get(row["native_id"], ())
    candidates = [directory for directory, cwd in matches if cwd == row["cwd"] and directory.is_dir()]
    if len(candidates) != 1:
        raise CoordinationError("Kimi native session is missing or ambiguous.")
    directory = candidates[0]
    state = _state(directory / "state.json", revision(directory / "state.json"))
    if not state or state["cwd"] != row["cwd"]:
        raise CoordinationError("Kimi session workspace changed.")
    path = directory / "agents/main/wire.jsonl"
    if path.resolve() != path:
        raise CoordinationError("Kimi journal is outside its native session.")
    turns, identifiers, tools = {}, set(), {}
    step_messages = set()
    turn = None
    with path.open("rb") as journal:
        size = os.fstat(journal.fileno()).st_size
        if size > MAX_WIRE:
            raise CoordinationError("Kimi history exceeds the supported read size.")
        header = json.loads(journal.readline(8192))
        if header.get("type") != "metadata" or header.get("protocol_version") not in WIRE_VERSIONS:
            raise CoordinationError("Unsupported Kimi wire version.")
        while journal.tell() < size:
            offset = journal.tell()
            line = journal.readline(min(MAX_LINE + 1, size - offset))
            if len(line) > MAX_LINE:
                raise CoordinationError("Kimi history contains an oversized record.")
            if not line.endswith(b"\n"):
                break
            record = json.loads(line)
            if not isinstance(record, dict) or record.get("agentId") != "main":
                continue
            kind = record.get("type")
            if kind == "turn.prompt":
                key = record.get("turnId")
                if type(key) is not int:
                    continue
                turn = turns.setdefault(key, {"id": str(record.get("promptId") or f"turn-{key}"), "status": "inProgress", "items": []})
            if turn is None:
                continue
            event = record.get("event")
            if isinstance(event, dict) and type(event.get("turnId")) is int and event["turnId"] in turns:
                target = turns[event["turnId"]]
            else:
                target = turn
            items = target["items"]
            if kind in {"turn.prompt", "turn.steer"}:
                identifier = str(record.get("messageId") or record.get("promptId") or offset)
                text = strip_coordination_preamble(_text(record.get("input")))
                if text and identifier not in identifiers:
                    items.append({"type": "userMessage", "id": identifier, "content": [{"type": "text", "text": text}]})
                    identifiers.add(identifier)
            elif kind == "context.append_loop_event":
                event = record.get("event", {})
                typ = event.get("type")
                identifier = str(event.get("uuid") or offset)
                if typ == "content.part" and identifier not in identifiers:
                    part = event.get("part") or {}
                    if part.get("type") == "text":
                        items.append({"id": identifier, "type": "agentMessage", "text": part.get("text", "")})
                    elif part.get("type") in {"think", "thinking"}:
                        items.append({"id": identifier, "type": "reasoning", "summary": [part.get("think") or part.get("text") or ""]})
                    identifiers.add(identifier)
                elif typ == "step.end" and event.get("messageId"):
                    step_messages.add(event["messageId"])
                elif typ == "tool.call" and event.get("toolCallId") not in tools:
                    identifier = event.get("toolCallId")
                    tool = {"id": identifier, "type": "mcpToolCall", "tool": event.get("name"),
                            "arguments": event.get("args"), "status": "inProgress"}
                    tools[identifier] = tool
                    items.append(tool)
                elif typ == "tool.result" and event.get("toolCallId") in tools:
                    result = event.get("result") or {}
                    tools[event["toolCallId"]].update(result=result.get("output"), status="failed" if result.get("isError") else "completed")
            elif kind == "context.append_message":
                message = record.get("message") or {}
                identifier = str(message.get("id") or offset)
                if message.get("role") == "assistant" and identifier not in identifiers and identifier not in step_messages and (message.get("origin") or {}).get("kind") != "hook_result":
                    text = _text(message.get("content"))
                    if text:
                        items.append({"type": "agentMessage", "id": identifier, "text": text})
                        identifiers.add(identifier)
            elif kind == "full_compaction.complete":
                items.append({"type": "contextCompaction", "id": str(offset), "detail": "Kimi completed context compaction."})
            elif (kind == "turn.ended" and turns.get(record.get("turnId")) is turn or
                    kind == "prompt.completed" and record.get("promptId") == turn["id"]):
                reason = record.get("reason")
                turn["status"] = ("failed" if reason in {"blocked", "failed"} else
                                  "interrupted" if reason in {"cancelled", "canceled", "interrupted"} else "completed")
    return {"id": row["thread_id"], "turns": list(turns.values()), "historyUnavailable": False}
