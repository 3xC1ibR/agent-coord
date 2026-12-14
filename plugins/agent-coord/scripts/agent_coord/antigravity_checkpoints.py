"""Read the summary Antigravity writes when it compacts a conversation.

A native compaction appends one ``CHECKPOINT`` step to the session's
``brain/<native id>/.system_generated/logs/transcript_full.jsonl``. Its
``content`` is the Markdown the model resumes from. Transcripts of long
conversations reach tens of megabytes, so only a bounded tail is scanned, and
a missing, unreadable or malformed file yields no summary rather than an error.
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path


TRANSCRIPT = Path(".system_generated") / "logs" / "transcript_full.jsonl"
# The checkpoint is written at the end of the file, moments before the prompt
# returns. Older checkpoints of the same session are never wanted.
SCAN_BYTES = 32 * 1024 * 1024
CHUNK_BYTES = 1024 * 1024
SUMMARY_CHARACTERS = 120_000
# Clock skew between the provider's timestamp and this process.
SKEW_SECONDS = 300
MARKERS = (b'"type": "CHECKPOINT"', b'"type":"CHECKPOINT"')


def brain_roots(profile):
    """Brain directories of Ribbon Field's private profile: agy acp first, then the standalone server."""
    profile = Path(profile)
    return [profile / "antigravity-acp" / "brain", profile / "brain"]


def _timestamp(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value).timestamp()
    except ValueError:
        return None


def _lines_from_end(stream, size, limit):
    """Yield complete lines from the end of the file, newest first, within ``limit`` bytes."""
    position, remainder, scanned = size, b"", 0
    while position > 0 and scanned < limit:
        step = min(CHUNK_BYTES, position, limit - scanned)
        position -= step
        scanned += step
        stream.seek(position)
        block = stream.read(step) + remainder
        lines = block.split(b"\n")
        # The first piece may be a partial line; keep it for the next block.
        remainder = lines.pop(0) if position > 0 else b""
        yield from reversed(lines)
    if position == 0 and remainder:
        yield remainder


def summary_text(content):
    """The checkpoint Markdown as a reader sees it: wrapper tags removed, length bounded."""
    lines = [line for line in content.strip().splitlines()
             if line.strip() not in {"<summary>", "</summary>"}]
    text = "\n".join(lines).strip()
    if len(text) > SUMMARY_CHARACTERS:
        omitted = len(text) - SUMMARY_CHARACTERS
        text = text[:SUMMARY_CHARACTERS].rstrip() + f"\n\n[{omitted:,} characters omitted]"
    return text


def latest_summary(roots, native_id, *, since=None):
    """Return ``{"summary", "createdAt"}`` for the newest checkpoint, or None.

    With ``since`` (Unix seconds), only a checkpoint written after that moment
    qualifies, so an older compaction is never attributed to a newer request.
    """
    if not isinstance(native_id, str) or not native_id or "/" in native_id or native_id in {".", ".."}:
        return None
    for root in roots:
        path = Path(root) / native_id / TRANSCRIPT
        try:
            with path.open("rb") as stream:
                size = path.stat().st_size
                for line in _lines_from_end(stream, size, SCAN_BYTES):
                    if not any(marker in line for marker in MARKERS):
                        continue
                    try:
                        step = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(step, dict) or step.get("type") != "CHECKPOINT":
                        continue
                    content = step.get("content")
                    if not isinstance(content, str) or not content.strip():
                        continue
                    created = _timestamp(step.get("created_at"))
                    if since is not None and (created is None or created < since - SKEW_SECONDS):
                        return None  # The newest checkpoint predates this compaction.
                    return {"summary": summary_text(content), "createdAt": step.get("created_at")}
        except OSError:
            continue
        return None
    return None
