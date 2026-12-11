"""Recover terminal Kimi errors omitted by ACP, scoped to one new prompt.

Read only the mapped main agent's canonical, versioned journal. A cursor excludes
previous prompts; identity and a byte anchor reject replaced/rewritten logs.
Only bounded error fields leave this reader, never prompts or tool contents.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import os
import time

from .kimi_usage import MissingJournal, WIRE_VERSIONS, _session_directory

MAX_BYTES = 64 * 1024 * 1024
MAX_LINE = 8 * 1024 * 1024
FLUSH_WAIT_SECONDS = 0.25
FLUSH_POLL_SECONDS = 0.005


class PromptJournal:
    def __init__(self, native_id, cwd):
        self.native_id, self.cwd = native_id, cwd
        self.expected_prompt_id = None
        self.started_ms = int(time.time() * 1000)
        self.path, self.identity, self.offset = None, None, 0
        self.anchor_digest, self.partial_line = None, False
        try:
            self.path = self._path()
            with self.path.open("rb") as journal:
                stat = os.fstat(journal.fileno())
                self.identity = (stat.st_dev, stat.st_ino)
                self.offset = stat.st_size
                journal.seek(max(0, self.offset - 128))
                anchor = journal.read(min(128, self.offset))
                self.anchor_digest = hashlib.sha256(anchor).hexdigest()
                self.partial_line = bool(anchor and not anchor.endswith(b"\n"))
        except (OSError, ValueError):
            # Some runtimes create the native state/journal on the first prompt.
            # Its turn.prompt timestamp must then prove the prompt is new.
            pass

    def snapshot(self, request_id):
        return {"request_id": request_id, "expected_prompt_id": self.expected_prompt_id, "native_id": self.native_id, "cwd": self.cwd,
                "started_ms": self.started_ms, "path": str(self.path) if self.path else None,
                "identity": self.identity, "offset": self.offset, "anchor_digest": self.anchor_digest,
                "partial_line": self.partial_line}

    @classmethod
    def restore(cls, record, native_id, cwd, request_id):
        if (not isinstance(record, dict) or record.get("native_id") != native_id or record.get("cwd") != cwd
                or not request_id or record.get("request_id") != request_id):
            return None
        identity, offset = record.get("identity"), record.get("offset")
        if (type(offset) is not int or offset < 0 or type(record.get("started_ms")) is not int or
                type(record.get("partial_line")) is not bool or
                identity is not None and (not isinstance(identity, (list, tuple)) or len(identity) != 2 or
                not all(type(value) is int for value in identity) or
                not re.fullmatch(r"[0-9a-f]{64}", str(record.get("anchor_digest"))))):
            return None
        cursor = cls.__new__(cls)
        cursor.native_id, cursor.cwd = native_id, cwd
        cursor.expected_prompt_id = record.get("expected_prompt_id")
        cursor.started_ms = record["started_ms"]
        cursor.path = Path(record["path"]) if record.get("path") else None
        cursor.identity = tuple(record["identity"]) if record.get("identity") else None
        cursor.offset, cursor.anchor_digest = record["offset"], record["anchor_digest"]
        cursor.partial_line = record["partial_line"]
        return cursor

    def _path(self):
        directory, _ = _session_directory(self.native_id, self.cwd, None)
        path = directory / "agents" / "main" / "wire.jsonl"
        if path.resolve() != path:
            raise ValueError("Kimi journal is outside its mapped main agent directory")
        return path

    def failure(self):
        deadline = time.monotonic() + FLUSH_WAIT_SECONDS
        while True:
            settled, failure = self._scan()
            if settled or time.monotonic() >= deadline:
                return failure
            time.sleep(FLUSH_POLL_SECONDS)

    def records(self, after=0):
        path = self._path()  # Revalidate native ID and cwd at completion.
        if self.path is not None and self.path != path:
            raise ValueError("Kimi journal identity or format changed")
        with path.open("rb") as journal:
            stat = os.fstat(journal.fileno())
            if self.identity is not None:
                if ((stat.st_dev, stat.st_ino) != self.identity or stat.st_size < self.offset):
                    raise ValueError("Kimi journal identity or format changed")
                journal.seek(max(0, self.offset - 128))
                if hashlib.sha256(journal.read(min(128, self.offset))).hexdigest() != self.anchor_digest:
                    raise ValueError("Kimi journal identity or format changed")
            if stat.st_size - self.offset > MAX_BYTES:
                raise ValueError("Kimi journal identity or format changed")
            journal.seek(0)
            header_line = journal.readline(MAX_LINE + 1)
            if len(header_line) > MAX_LINE:
                raise ValueError("Kimi journal identity or format changed")
            if not header_line.endswith(b"\n"):
                return
            header = json.loads(header_line)
            if not isinstance(header, dict) or header.get("type") != "metadata" or header.get("protocol_version") not in WIRE_VERSIONS:
                raise ValueError("Kimi journal identity or format changed")
            journal.seek(self.offset or journal.tell())
            # Never interpret the suffix of a record already being written
            # at submission as a new event.
            if self.partial_line:
                partial = journal.readline(MAX_LINE + 1)
                if len(partial) > MAX_LINE:
                    raise ValueError("Kimi journal identity or format changed")
                if not partial.endswith(b"\n"):
                    return
            if after:
                journal.seek(max(after, journal.tell()))
            while journal.tell() < stat.st_size:
                line = journal.readline(min(MAX_LINE + 1, stat.st_size - journal.tell()))
                if len(line) > MAX_LINE:
                    raise ValueError("Invalid Kimi journal record")
                if not line.endswith(b"\n"):
                    break  # Ignore an incomplete tail after a terminal event.
                record = json.loads(line)
                if not isinstance(record, dict) or record.get("type") == "metadata":
                    raise ValueError("Invalid Kimi journal record")
                if record.get("agentId") != "main":
                    continue
                yield journal.tell(), record

    def compaction(self, prior=None):
        operation = dict(prior or {})
        try:
            for offset, record in self.records(operation.get("offset", 0)):
                operation["offset"] = offset
                if self.identity is None and record.get("time", 0) < self.started_ms:
                    continue
                kind = record.get("type")
                if kind == "full_compaction.begin":
                    operation.update(phase="running", source=record.get("source") if record.get("source") in {"manual", "auto"} else None)
                elif kind == "context.apply_compaction" and operation.get("phase") in {"running", "requested"}:
                    operation["phase"] = "applied"
                    for key in ("tokensBefore", "tokensAfter", "compactedCount"):
                        if type(record.get(key)) is int and record[key] >= 0:
                            operation[key] = record[key]
                elif kind in {"full_compaction.complete", "full_compaction.cancel"} and "phase" in operation:
                    operation["phase"] = "completed" if kind.endswith(".complete") else "cancelled"
        except (FileNotFoundError, MissingJournal):
            pass
        except (OSError, ValueError, TypeError):
            if operation.get("phase"):
                operation["phase"] = "unknown"
        return operation

    def _scan(self):
        turn_id, prompt_id = None, None
        settled, failure, step_failure, blocked_hook = False, None, None, None
        try:
            for _, record in self.records():
                fresh = (self.identity is not None
                         or (isinstance(record.get("time"), (int, float)) and record["time"] >= self.started_ms))
                kind = record.get("type")
                if self.expected_prompt_id and record.get("promptId") not in (None, self.expected_prompt_id):
                    continue
                if kind == "turn.prompt":
                    if not fresh:
                        continue
                    turn_id, prompt_id = record.get("turnId"), record.get("promptId")
                    settled, failure, step_failure, blocked_hook = False, None, None, None
                elif kind in {"prompt.submitted", "prompt.started"}:
                    if not fresh:
                        continue
                    if prompt_id != record.get("promptId"):
                        turn_id, prompt_id = None, record.get("promptId")
                        settled, failure, step_failure, blocked_hook = False, None, None, None
                elif (kind == "context.append_message" and prompt_id is not None and not settled
                      and record.get("turnId", turn_id) == turn_id and record.get("promptId", prompt_id) == prompt_id):
                    diagnostic = _blocked_hook(record.get("message"))
                    if diagnostic:
                        blocked_hook = diagnostic
                elif (turn_id is not None and kind == "turn.step.interrupted"
                      and record.get("turnId") == turn_id and record.get("reason") == "error"):
                    step_failure = _step_error(record.get("message"))
                elif (turn_id is not None and kind == "turn.ended"
                      and record.get("turnId") == turn_id):
                    settled = True
                    if record.get("reason") == "failed":
                        failure = (_error(record.get("error")) or step_failure
                                   or {"message": "Kimi's native turn failed without error details."})
                    else:
                        failure, step_failure = None, None
                elif kind in {"prompt.completed", "prompt.aborted"}:
                    if prompt_id is not None and record.get("promptId") == prompt_id:
                        settled = True
                        if kind == "prompt.completed" and record.get("reason") == "blocked":
                            failure = blocked_hook or {"message": "Kimi blocked the prompt before completion."}
                        elif kind == "prompt.completed" and record.get("reason") == "failed" and failure is None:
                            failure = step_failure or {"message": "Kimi's native prompt failed without error details."}
                    elif turn_id is None and prompt_id is None and fresh:
                        prompt_id = record.get("promptId")
                        settled = True
                        if kind == "prompt.completed" and record.get("reason") == "failed":
                            failure = {"message": "Kimi's native prompt failed without error details."}
            return settled, failure or step_failure
        except FileNotFoundError:
            return self.identity is not None, None
        except (OSError, ValueError, TypeError, AttributeError):
            return True, None


def _blocked_hook(message):
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    origin = message.get("origin")
    if (not isinstance(origin, dict) or origin.get("kind") != "hook_result"
            or origin.get("event") != "UserPromptSubmit" or origin.get("blocked") is not True):
        return None
    parts = message.get("content")
    for part in parts[:8] if isinstance(parts, list) else []:
        text = part.get("text") if isinstance(part, dict) else None
        if isinstance(text, str) and re.search(
            r"""can't open file ['"](?:[^\r\n'"]*/(?:plugins/agent-coord/scripts|Contents/Resources/backend))"""
            r"""/agent-coord-hook['"]: \[Errno 2\] No such file or directory""", text[:8192]
        ):
            return {"message": "Kimi blocked the prompt because the registered Ribbon Field hook executable is missing. "
                               "Reinstall the managed hook and retry."}
    return {"message": "The Kimi UserPromptSubmit hook blocked the prompt. Review the configured hook before retrying."}


def _step_error(value):
    if isinstance(value, str) and value.strip():
        return {"message": value.strip()[:2000]}
    return {"message": "Kimi's native turn failed without error details."}


def _error(value):
    if not isinstance(value, dict) or not isinstance(value.get("message"), str) or not value["message"].strip():
        return None
    result = {"message": value["message"][:2000]}
    for key in ("code", "name"):
        if isinstance(value.get(key), str):
            result[key] = value[key][:200]
    if isinstance(value.get("retryable"), bool):
        result["retryable"] = value["retryable"]
    details = value.get("details")
    if isinstance(details, dict) and type(details.get("statusCode")) is int:
        result["statusCode"] = details["statusCode"]
    return result
