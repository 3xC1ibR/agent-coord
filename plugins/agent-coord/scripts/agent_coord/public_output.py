"""Bounded, conversation-local projection of public assistant prose.

This is an observation surface, never a provider controller or transcript export.
Its volatile replay cursor is replaced after restart/eviction; consumers reconcile
through the public snapshot, retaining their own delivery offsets.
"""
from __future__ import annotations

import copy
import secrets
import threading
import time
from collections import OrderedDict, deque

from .store import CoordinationError

MAX_THREADS = 16
MAX_TURNS = 10
MAX_MESSAGES = 64
MAX_MESSAGE_CHARACTERS = 64 * 1024
MAX_SNAPSHOT_CHARACTERS = 256 * 1024
MAX_EVENTS = 512
MAX_REPLAY_CHARACTERS = 1024 * 1024
MAX_DELTA_CHARACTERS = 16 * 1024
PHASES = (None, "commentary", "final_answer")
STATUSES = frozenset({"inProgress", "idle", "completed", "failed", "interrupted"})


def _status(value):
    return value if isinstance(value, str) and value in STATUSES else "idle"


def _identifier(value):
    return isinstance(value, str) and 0 < len(value) <= 200


def _public_items(turn):
    """Copy an explicit allowlist before review gating or serialization."""
    return [{"id": item["id"], "type": "agentMessage", "phase": item.get("phase"),
             "text": item["text"]}
            for item in turn.get("items") or []
            if isinstance(item, dict) and item.get("type") == "agentMessage"
            and _identifier(item.get("id")) and item.get("phase") in PHASES
            and isinstance(item.get("text"), str)]


class _Thread:
    def __init__(self, thread_id, provider):
        self.thread_id, self.provider = thread_id, provider
        # JSON-safe, opaque namespace. An old/unknown cursor always resets.
        self.cursor = self.floor = secrets.randbelow(1 << 52) + 1
        self.turns = OrderedDict()
        self.events = deque()
        self.replay_characters = 0
        self.truncated = False
        self.disconnected = False

    def emit(self, kind, **fields):
        self.cursor += 1
        record = {"type": kind, "cursor": self.cursor, "thread_id": self.thread_id, **fields}
        self.events.append(record)
        self.replay_characters += len(record.get("text", ""))
        while len(self.events) > MAX_EVENTS or self.replay_characters > MAX_REPLAY_CHARACTERS:
            old = self.events.popleft()
            self.floor = old["cursor"]
            self.replay_characters -= len(old.get("text", ""))

    def turn(self, turn_id, status="inProgress"):
        if turn_id not in self.turns:
            self.turns[turn_id] = {"turn_id": turn_id, "status": _status(status),
                                   "messages": OrderedDict(), "evicted": False}
            while len(self.turns) > MAX_TURNS:
                self.turns.popitem(last=False)
                self.truncated = True
        return self.turns[turn_id]

    def message(self, turn_id, item, *, completed=False, seed=False):
        if (not isinstance(item, dict) or item.get("type") != "agentMessage"
                or not _identifier(item.get("id"))):
            return
        turn = self.turn(turn_id)
        if turn["status"] in {"failed", "interrupted"} and not seed:
            return  # Late provider output cannot alter a stopped public turn.
        messages, item_id = turn["messages"], item["id"]
        if item.get("phase") not in PHASES:
            if messages.pop(item_id, None) is not None and not seed:
                self.emit("reset")
            return
        if not isinstance(item.get("text"), str):
            return
        text, phase = item["text"], item.get("phase")
        old = messages.get(item_id)
        if seed and old is not None:
            return  # Live events received during a disk read are newer.
        if old and old["text"] == text and old["phase"] == phase and (old["completed"] or not completed):
            return
        if not completed and old and old["phase"] == phase and old["text"].startswith(text):
            return  # A buffered start predates the snapshot that seeded this item.
        limit = min(MAX_MESSAGE_CHARACTERS, MAX_SNAPSHOT_CHARACTERS)
        clipped = len(text) > limit
        text = text[:limit]
        self.make_room(turn_id, item_id, len(text))
        entry = {"item_id": item_id, "phase": phase, "text": text, "completed": completed}
        messages[item_id] = entry
        if clipped:
            self.truncated = True
        if seed:
            return
        fields = {"turn_id": turn_id, "item_id": item_id, "phase": phase}
        if old is None:
            self.emit("message_started", **fields)
        if completed:
            if clipped:
                self.emit("reset")
            else:
                self.emit("message_completed", **fields, text=text, end_offset=len(text))
        elif text and (old is None or text.startswith(old["text"])):
            self.delta_records(fields, text[len(old["text"]) if old else 0:], len(old["text"]) if old else 0)
        elif old and text != old["text"]:
            self.emit("reset")

    def make_room(self, turn_id, item_id, characters):
        """Evict oldest history, preserving the message currently being extended."""
        while True:
            others = [(t, key, value) for tid, t in self.turns.items()
                      for key, value in t["messages"].items() if (tid, key) != (turn_id, item_id)]
            if len(others) < MAX_MESSAGES and sum(len(m["text"]) for _, _, m in others) + characters <= MAX_SNAPSHOT_CHARACTERS:
                return
            if not others:
                return
            turn, key, _ = others[0]
            del turn["messages"][key]
            turn["evicted"] = True
            self.truncated = True

    def delta_records(self, fields, text, start):
        for index in range(0, len(text), MAX_DELTA_CHARACTERS):
            piece = text[index:index + MAX_DELTA_CHARACTERS]
            self.emit("text_delta", **fields, text=piece,
                      start_offset=start + index, end_offset=start + index + len(piece))

    def delta(self, turn_id, item_id, text, start_offset, end_offset):
        turn = self.turns.get(turn_id)
        entry = turn["messages"].get(item_id) if turn else None
        if (not entry or turn["status"] != "inProgress" or entry["completed"]
                or not isinstance(text, str) or not text):
            return  # Unknown items are never assumed public.
        start = len(entry["text"])
        if (type(start_offset) is not int or type(end_offset) is not int or start_offset < 0
                or end_offset != start_offset + len(text)):
            self.emit("reset")
            return
        if end_offset <= start and entry["text"][start_offset:end_offset] == text:
            return  # The resident snapshot already included this buffered delta.
        if start_offset != start:
            self.emit("reset")
            return
        available = max(0, min(MAX_MESSAGE_CHARACTERS, MAX_SNAPSHOT_CHARACTERS) - start)
        self.make_room(turn_id, item_id, start + min(len(text), available))
        entry["text"] += text[:available]
        if len(text) > available:
            self.truncated = True
            self.emit("reset")
            return
        self.delta_records({"turn_id": turn_id, "item_id": item_id, "phase": entry["phase"]}, text, start)

    def snapshot(self):
        return {"thread_id": self.thread_id, "cursor": self.cursor, "truncated": self.truncated,
                "turns": [{"turn_id": t["turn_id"], "status": t["status"],
                           "messages": [{k: m[k] for k in ("item_id", "phase", "text")}
                                        for m in t["messages"].values()]}
                          for t in self.turns.values()]}


class PublicOutput:
    def __init__(self, sessions):
        self.sessions = sessions
        self.changed = threading.Condition(threading.RLock())
        self.threads = OrderedDict()

    def _seed(self, state, turns):
        # Only public candidate fields enter the existing review gate. Hidden
        # draft items are then removed before entering the external projection.
        selected = {"id": state.thread_id, "turns": [
            {"id": t["id"], "status": _status(t.get("status")), "items": _public_items(t)}
            for t in turns[-MAX_TURNS:] if isinstance(t, dict) and _identifier(t.get("id"))]}
        public = self.sessions.reviews.public_history(state.thread_id, selected)
        with self.changed:
            live_turns = state.turns
            # Disk history precedes output received while the window was read.
            # Merge live turns last, then apply the same bounded-window policy.
            state.turns = OrderedDict()
            for turn in public.get("turns", [])[-MAX_TURNS:]:
                if not _identifier(turn.get("id")):
                    continue
                gated, _ = self.sessions.reviews.public_event(
                    "turn/completed", {"threadId": state.thread_id, "turn": turn})
                turn = gated["turn"]
                current = state.turn(turn["id"], turn.get("status"))
                current["status"] = _status(turn.get("status"))
                for item in turn.get("items") or []:
                    state.message(turn["id"], item, completed=turn.get("status") != "inProgress", seed=True)
            for turn_id, live in live_turns.items():
                if turn_id in state.turns:
                    state.turns.move_to_end(turn_id)
                current = state.turn(turn_id, live["status"])
                current["status"] = live["status"]
                current["evicted"] |= live["evicted"]
                for message in live["messages"].values():
                    current["messages"].pop(message["item_id"], None)
                    state.message(turn_id, {"id": message["item_id"], "type": "agentMessage",
                                          "phase": message["phase"], "text": message["text"]},
                                  completed=message["completed"], seed=True)
            state.truncated |= len(turns) > MAX_TURNS or len(public.get("turns", [])) > MAX_TURNS

    def ensure(self, thread_id):
        if not _identifier(thread_id) or thread_id == "*" or "/" in thread_id:
            raise CoordinationError("Choose one exact app conversation.")
        record = self.sessions._record(thread_id)
        if record["client"] not in {"codex", "claude"}:
            raise CoordinationError("Public output supports Codex and Claude app conversations.")
        with self.sessions.lock:
            with self.changed:
                state = self.threads.get(thread_id)
                if state is not None:
                    self.threads.move_to_end(thread_id)
                    return state
                state = _Thread(thread_id, record["client"])
                self.threads[thread_id] = state
                while len(self.threads) > MAX_THREADS:
                    self.threads.popitem(last=False)
                self.changed.notify_all()
            resident = self.sessions.histories.get(thread_id)
            if resident is not None:
                self._seed(state, resident.get("turns") or [])
                return state
        # Windowed local storage only: no provider calls or full-history reads.
        saved = self.sessions.store.transcripts.read_window(thread_id, limit=MAX_TURNS)
        if saved:
            self._seed(state, saved.get("turns") or [])
            state.truncated |= bool(saved.get("earlierTurns"))
        return state

    def snapshot(self, thread_id):
        state = self.ensure(thread_id)
        with self.changed:
            return state.snapshot()

    def observe(self, events):
        """Observe events only after their public/review gate and publication."""
        if not self.threads:
            return
        events = [event for event in events if event.get("method") == "bridge/disconnected"
                  or (event.get("params") or {}).get("threadId") in self.threads]
        if not events:
            return
        # A projection enabled after this filter seeds the canonical history,
        # including these events; its causal offsets prevent later replay.
        with self.changed:
            for event in events:
                method, params = event.get("method"), event.get("params") or {}
                if method == "bridge/disconnected":
                    for state in self.threads.values():
                        if state.provider == "codex" and not state.disconnected:
                            state.emit("disconnected")
                            state.disconnected = True
                    continue
                state = self.threads.get(params.get("threadId"))
                if state is None:
                    continue
                if method == "thread/closed":
                    state.emit("disconnected")
                    continue
                turn = params.get("turn") or {}
                turn_id = params.get("turnId") or turn.get("id")
                if not _identifier(turn_id):
                    continue
                if method == "turn/started":
                    if turn_id not in state.turns:
                        state.turn(turn_id)
                        state.emit("turn_started", turn_id=turn_id)
                    state.disconnected = False
                elif method in {"item/started", "item/completed"}:
                    state.message(turn_id, params.get("item"), completed=method == "item/completed")
                elif method == "item/agentMessage/delta" and "reviewStage" not in params:
                    state.delta(turn_id, params.get("itemId"), params.get("delta"),
                                params.get("publicTextStartOffset"), params.get("publicTextEndOffset"))
                elif method == "turn/completed":
                    status = _status(turn.get("status"))
                    current = state.turn(turn_id)
                    if status not in {"failed", "interrupted"}:
                        for item in turn.get("items") or []:
                            if (isinstance(item, dict) and item.get("type") == "agentMessage"
                                    and item.get("phase") not in PHASES):
                                state.message(turn_id, item, completed=True)
                        items = _public_items(turn)
                        resident = set(current["messages"])
                        had_evictions = current["evicted"]
                        boundary = max((index for index, item in enumerate(items) if item["id"] in resident), default=-1)
                        for index, item in enumerate(items):
                            # Completion is an authoritative snapshot, not a replay
                            # of messages evicted from the bounded public window.
                            if (had_evictions and item["id"] not in current["messages"]
                                    and (not resident or index <= boundary)):
                                continue
                            state.message(turn_id, item, completed=True)
                    if current["status"] != status:
                        current["status"] = status
                        state.emit("turn_completed", turn_id=turn_id, status=status)
            self.changed.notify_all()

    def events_after(self, thread_id, after, timeout=1):
        state = self.ensure(thread_id)
        deadline = time.monotonic() + timeout
        with self.changed:
            while self.threads.get(thread_id) is state and after == state.cursor and not self.sessions.closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.changed.wait(remaining)
            if self.threads.get(thread_id) is not state or not state.floor <= after <= state.cursor:
                return [{"type": "reset", "thread_id": thread_id, "cursor": state.cursor}]
            return copy.deepcopy([event for event in state.events if event["cursor"] > after])
