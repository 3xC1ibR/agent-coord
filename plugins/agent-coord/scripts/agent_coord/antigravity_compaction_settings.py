"""The user's Antigravity automatic-compaction threshold, shared by every device.

agy has no automatic compaction setting. Long sessions otherwise grow toward the
model's 1M-2M window, and every turn re-reads that context from quota. Ribbon
Field therefore compacts an idle conversation once its context reaches this
threshold. The value lives in the coordination database so the Mac app, desktop
browsers and phones share one authoritative value, and background turns honor it
with no interface open. The provider reads it on every check, so a saved change
applies to the next completed turn without restarting the runtime.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading

DEFAULT_TOKENS = 750_000
MINIMUM_TOKENS = 100_000
MAXIMUM_TOKENS = 1_048_576
# An explicitly set environment variable overrides the saved setting, for the
# command line and tests. 0 disables automatic compaction.
ENVIRONMENT = "AGENT_COORD_ANTIGRAVITY_AUTO_COMPACT_TOKENS"
RANGE_MESSAGE = (f"Enter a number of tokens from {MINIMUM_TOKENS:,} to {MAXIMUM_TOKENS:,}, "
                 "or turn off automatic compaction.")

_LOGGER = logging.getLogger(__name__)
_LOCK = threading.Lock()
# The last value read per database, used when a later read fails so a
# transient database fault never re-enables compaction the user turned off.
_LAST_READ = {}


def initialize(db):
    # threshold_tokens is NULL while the user follows the default. Turning
    # compaction off keeps the chosen threshold for when it is turned back on.
    db.execute("""CREATE TABLE IF NOT EXISTS antigravity_compaction_settings (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        threshold_tokens INTEGER CHECK (threshold_tokens IS NULL OR threshold_tokens > 0)
    )""")


def environment_threshold():
    """The explicitly configured environment threshold, or None when unset or invalid."""
    raw = os.environ.get(ENVIRONMENT, "").strip().replace("_", "")
    if not raw:
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        return None


def _key(store):
    return str(getattr(store, "database_path", id(store)))


def _saved(store):
    """(enabled, threshold or None for the default) as saved by the user."""
    try:
        with store.reading(), store._connection() as db:
            row = db.execute("SELECT enabled, threshold_tokens FROM antigravity_compaction_settings WHERE id = 1").fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return True, None
        with _LOCK:
            if _key(store) in _LAST_READ:
                _LOGGER.warning("Could not read the Antigravity compaction threshold; using the last value read: %s", exc)
                return _LAST_READ[_key(store)]
        raise
    value = (True, None) if row is None else (bool(row[0]), row[1])
    with _LOCK:
        _LAST_READ[_key(store)] = value
    return value


def _effective(enabled, configured):
    return (DEFAULT_TOKENS if configured is None else configured) if enabled else 0


def threshold(store=None):
    """Context tokens that trigger automatic compaction after a turn; 0 disables it."""
    configured = environment_threshold()
    if configured is not None:
        return configured
    if store is None:
        return DEFAULT_TOKENS
    try:
        return _effective(*_saved(store))
    except Exception as exc:  # noqa: BLE001 - compaction is an optimization; never fail a turn over it.
        _LOGGER.warning("Could not read the Antigravity compaction threshold; using the default: %s", exc)
        return DEFAULT_TOKENS


def _describe(enabled, configured):
    return {"enabled": enabled,
            "threshold_tokens": DEFAULT_TOKENS if configured is None else configured,
            "custom": configured is not None,
            # The value the provider uses, before any environment override.
            "effective_tokens": _effective(enabled, configured),
            "default_tokens": DEFAULT_TOKENS,
            "minimum_tokens": MINIMUM_TOKENS,
            "maximum_tokens": MAXIMUM_TOKENS,
            # The value in force when an environment variable overrides the setting.
            "environment_tokens": environment_threshold()}


def settings(store):
    return _describe(*_saved(store))


def configure(store, body):
    """Change whether compaction is on and its threshold.

    threshold_tokens is a number of tokens, null for the default, or 0 to turn
    compaction off while keeping the saved threshold.
    """
    from .store import CoordinationError
    if not isinstance(body, dict) or not body or set(body) - {"enabled", "threshold_tokens"}:
        raise CoordinationError("Send enabled (true or false), threshold_tokens (a number of tokens or null), or both.")
    if "enabled" in body and type(body["enabled"]) is not bool:
        raise CoordinationError("Send enabled as true or false.")
    value = body.get("threshold_tokens")
    if "threshold_tokens" in body and value is not None and (
            type(value) is not int or value != 0 and not MINIMUM_TOKENS <= value <= MAXIMUM_TOKENS):
        raise CoordinationError(RANGE_MESSAGE)
    if value == 0 and body.get("enabled") is True:
        raise CoordinationError("A threshold of 0 turns automatic compaction off; send a number of tokens to turn it on.")
    with store.database_operation("antigravity_compaction.configure", priority="foreground"), store._connection() as db:
        row = db.execute("SELECT enabled, threshold_tokens FROM antigravity_compaction_settings WHERE id = 1").fetchone()
        enabled, configured = (True, None) if row is None else (bool(row[0]), row[1])
        if "threshold_tokens" in body:
            if value == 0:
                enabled = False
            else:
                configured = value
        if "enabled" in body:
            enabled = body["enabled"]
        db.execute("""INSERT INTO antigravity_compaction_settings (id, enabled, threshold_tokens) VALUES (1, ?, ?)
            ON CONFLICT (id) DO UPDATE SET enabled = excluded.enabled, threshold_tokens = excluded.threshold_tokens""",
            (enabled, configured))
    with _LOCK:
        _LAST_READ[_key(store)] = (enabled, configured)
    return _describe(enabled, configured)
