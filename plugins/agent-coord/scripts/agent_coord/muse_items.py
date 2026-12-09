"""Conversion of native Muse Session Protocol items to Ribbon Field transcript items.

Dependency-free so transcript replay can normalize journaled native Muse frames
without importing the Muse adapter.
"""
from __future__ import annotations

import json

from .output_retention import RETENTION_FIELD


def native_item_view(native: dict) -> dict:
    """The Ribbon Field transcript item that shows one native Muse item."""
    item = {"id": native["itemId"], "status": native.get("status", "inProgress")}
    kind = native["kind"]
    if kind == "agentMessage":
        phase = native.get("messagePhase", "finalAnswer")
        return {**item, "type": kind, "text": native.get("text", ""),
                "phase": {"finalAnswer": "final_answer"}.get(phase, phase)}
    if kind == "reasoning":
        return {**item, "type": kind, "summary": native.get("summary") or [native.get("text", "")]}
    if kind == "compaction":
        detail = {"noop": "No history needed compaction.", "failed": "Muse could not compact this context.",
                  "cancelled": "Compaction was cancelled.", "compacted": "Muse compacted the conversation."
                  }.get(native.get("outcome"), "Compaction in progress.")
        if native.get("reason"):
            detail += " " + native["reason"].replace("_", " ")
        return {**item, "type": "contextCompaction", "detail": detail}
    if kind == "workflow":
        lines = [native.get("message") or native.get("fallbackText") or "Workflow"]
        for child in native.get("children", []):
            label = child.get("label") or "Research task"
            state = child.get("terminal") or child.get("status", "unknown")
            lines.append(f"{label}: {state}")
        return {**item, "type": "mcpToolCall", "tool": "workflow", "arguments": {},
                "nativeKind": kind, "workflowRunId": native.get("workflowRunId"), "result": "\n".join(lines)}
    args = native.get("args", "{}")
    try:
        args = json.loads(args)
    except (TypeError, ValueError):
        pass
    converted = {**item, "type": "mcpToolCall", "tool": native.get("tool") or native.get("label") or kind,
                 "arguments": args,
                 "result": native.get("visibleOutput") or native.get("failureReason") or native.get("fallbackText", "")}
    if native.get(RETENTION_FIELD) and converted["result"]:
        converted[RETENTION_FIELD] = native[RETENTION_FIELD]
    if isinstance(native.get("outputSequence"), int):
        converted["outputSequence"] = native["outputSequence"]
    return converted


def is_native_item(item) -> bool:
    """Whether ``item`` is a native Muse item (keyed by ``itemId``), not a normalized one."""
    return (isinstance(item, dict) and "id" not in item and isinstance(item.get("itemId"), str)
            and bool(item["itemId"]) and isinstance(item.get("kind"), str))


def apply_native_delta(native: dict, field: str, delta: str) -> bool:
    """Append an ``item/delta`` to a native item's text field. Returns whether it applied.

    ``visibleOutput`` (spelled ``output`` by some frames) is the caller's to accumulate.
    """
    if field in {"text", "args"}:
        native[field] = (native.get(field) or "") + delta
        return True
    if field.startswith("summary.") and field[len("summary."):].isdigit():
        index = int(field[len("summary."):])
        if index > 100:
            return False
        summary = native.setdefault("summary", [])
        while len(summary) <= index:
            summary.append("")
        summary[index] += delta
        return True
    return False
