"""Ledger of the error alerts the Ribbon Field interface shows.

An error response of the browser API and an error banner of the web interface
are otherwise visible for ten seconds and then lost. Each distinct alert is
kept here once, identified by a deterministic fingerprint, with a count of its
occurrences and the record of its triage.

Recording is strictly secondary to the request that failed: a report is
accepted in memory, written by a short-lived background worker, and never
raises to its caller.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import unquote, urlsplit

from .store import CoordinationError

SOURCES = ("server_api", "client_toast", "client_exception", "provider_turn")
CLIENT_SOURCES = ("client_toast", "client_exception")
SEVERITIES = ("defect", "validation", "busy")
RETAINED_ROWS = 1000
RETAINED_SECONDS = 30 * 86400
MAXIMUM_PENDING_FINGERPRINTS = 256
MESSAGE_LIMIT = 1000
DETAILS_LIMIT = 4000
ROUTE_LIMIT = 200
FINGERPRINT_LENGTH = 16

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_HEXADECIMAL = re.compile(r"\b(?:0x)?(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}\b")
_PATH = re.compile(r"(?<![\w<])(?:~|\.{1,2})?/(?:[\w.@%+=:,~-]+/)+[\w.@%+=:,~-]*")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_SPACE = re.compile(r"\s+")
_THREAD_ROUTE = re.compile(r"^/api/browser/(?:sessions|threads|conversations)/([^/]+)")
# The segment after one of these names a member of the collection.
_COLLECTIONS = frozenset({"sessions", "threads", "conversations", "turns", "images", "requests"})

# The interface words a request the user can correct as an instruction or as a
# statement of the accepted form. Anything else returned for a conversation is
# treated as a defect, so a provider failure is never filed as a user mistake.
_VALIDATION_OPENING = re.compile(
    r"^(?:choose|enter|select|provide|supply|use|send|add|name|pick|specify|only|each|at (?:least|most)|"
    r"invalid|unknown|unsupported|expected|reopen|close|stop|wait|resolve|review|type|attach|remove|"
    r"request body is|not found)\b", re.IGNORECASE)
_VALIDATION_PHRASE = re.compile(
    r"\b(?:must be|must contain|must not|is required|are required|cannot be empty|is too long|too large|"
    r"accepts an empty object|true or false|not found in this workspace)\b", re.IGNORECASE)
_BUSY_PHRASE = re.compile(
    r"database is locked|database table is locked|\bbusy\b|try again shortly|runtime maintenance is pausing", re.IGNORECASE)
_CONNECTIVITY_PHRASE = re.compile(
    r"failed to fetch|load failed|networkerror|network connection was lost|network request failed|"
    r"internet connection appears to be offline|could not connect to the server|timed out|"
    r"was aborted|fetch is aborted|signal is aborted|unreadable response", re.IGNORECASE)
_BUSY_CLASSES = frozenset({"ProviderQuotaExceeded", "ProviderUnavailable", "BrowserBusyError", "BrowserTurnChangedError", "JournalBusy", "AbortError", "TimeoutError"})
_VALIDATION_CLASSES = frozenset({"ValidationError", "FolderUnavailableError", "WorkspaceUnavailable"})
_VALIDATION_STATUSES = frozenset({404, 405, 411, 413, 415, 422})
_BUSY_STATUSES = frozenset({429, 503})

_LOGGER = logging.getLogger(__name__)


def ensure_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS ui_error_alerts (
            fingerprint TEXT PRIMARY KEY,
            source TEXT NOT NULL,
            severity TEXT NOT NULL,
            route TEXT NOT NULL,
            http_method TEXT,
            http_status INTEGER,
            error_class TEXT NOT NULL,
            sample_message TEXT NOT NULL,
            sample_thread_id TEXT,
            details_json TEXT,
            occurrence_count INTEGER NOT NULL DEFAULT 1,
            first_seen_at REAL NOT NULL,
            last_seen_at REAL NOT NULL,
            triaged_at REAL,
            triaged_by TEXT,
            resolution_note TEXT
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS ui_error_alerts_severity_idx ON ui_error_alerts(severity, last_seen_at)")


def normalize_route(route: Any) -> str:
    """Reduce a request path to its template: identifiers become ``{id}``."""
    path = urlsplit(str(route or "")).path or "/"
    segments, member = [], False
    for segment in path.split("/")[:12]:
        decoded = unquote(segment)
        identifier = bool(segment) and (
            member or _UUID.search(decoded) or decoded.isdigit() or "%" in segment or ":" in decoded
            or len(decoded) > 40 or (len(decoded) >= 8 and _HEXADECIMAL.fullmatch(decoded)))
        segments.append("{id}" if identifier else segment)
        member = segment in _COLLECTIONS
    return "/".join(segments)[:ROUTE_LIMIT]


def normalize_message(message: Any) -> str:
    """Reduce a message to its template: identifiers, paths and numbers are removed."""
    text = _UUID.sub("<id>", str(message or ""))
    text = _PATH.sub("<path>", text)
    text = _HEXADECIMAL.sub("<id>", text)
    text = _NUMBER.sub("<n>", text)
    return _SPACE.sub(" ", text).strip()[:300]


def fingerprint(source: str, route: Any, error_class: str, message: Any) -> str:
    material = "\x1f".join((source, normalize_route(route), error_class or "", normalize_message(message)))
    return hashlib.sha256(material.encode()).hexdigest()[:FINGERPRINT_LENGTH]


def thread_of_route(route: Any) -> str | None:
    matched = _THREAD_ROUTE.match(urlsplit(str(route or "")).path)
    return unquote(matched.group(1))[:200] if matched else None


def classify(source: str, error_class: str, http_status: int | None, message: Any, route: Any = "") -> str:
    """Separate contention and correctable input from failures that need repair."""
    text = str(message or "")
    if error_class in _BUSY_CLASSES or http_status in _BUSY_STATUSES or _BUSY_PHRASE.search(text):
        return "busy"
    if source in CLIENT_SOURCES and http_status is None and _CONNECTIVITY_PHRASE.search(text):
        # The device lost the backend (a restart, sleep or an unreachable network).
        return "busy"
    if source == "client_exception":
        return "defect"
    if http_status is not None and http_status >= 500:
        return "defect"
    if error_class in _VALIDATION_CLASSES or http_status in _VALIDATION_STATUSES:
        return "validation"
    if error_class in {"OSError", "SubmissionUncertainError"} or error_class.endswith(("TypeError", "ReferenceError", "RangeError")):
        return "defect"
    # Settings can request voices before the optional local speech server starts.
    if text.startswith(("Cannot load Kokoro voices.", "Cannot reach Kokoro.")):
        return "validation"
    if text[:1].isupper() and (_VALIDATION_OPENING.search(text) or _VALIDATION_PHRASE.search(text)):
        return "validation"
    return "defect"


def _bounded_details(details: Any) -> str | None:
    if not isinstance(details, dict) or not details:
        return None
    bounded = {}
    for key, value in list(details.items())[:16]:
        if isinstance(value, str):
            value = value[:2000]
        elif not (value is None or isinstance(value, (bool, int, float))):
            continue
        bounded[str(key)[:60]] = value
    encoded = json.dumps(bounded, sort_keys=True)
    while len(encoded) > DETAILS_LIMIT and bounded:
        longest = max(bounded, key=lambda key: len(str(bounded[key])))
        del bounded[longest]
        encoded = json.dumps(bounded, sort_keys=True)
    return encoded if bounded else None


def build_alert(*, source: str, route: Any, error_class: Any, message: Any, http_method: Any = None,
                http_status: Any = None, thread_id: Any = None, details: Any = None, seen_at: float) -> dict:
    """Validate and bound one report; the result is ready for ``write_alerts``."""
    if source not in SOURCES:
        raise CoordinationError("Unknown interface alert source.")
    text = _SPACE.sub(" ", str(message or "")).strip()[:MESSAGE_LIMIT]
    if not text:
        raise CoordinationError("An alert needs a message.")
    error_class = re.sub(r"[^\w.]", "", str(error_class or ""))[:80] or "Error"
    status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None
    method = str(http_method).upper()[:10] if isinstance(http_method, str) and http_method.isalpha() else None
    thread = str(thread_id)[:200] if isinstance(thread_id, str) and thread_id else thread_of_route(route)
    return {
        "fingerprint": fingerprint(source, route, error_class, text),
        "source": source,
        "severity": classify(source, error_class, status, text, route),
        "route": normalize_route(route),
        "http_method": method,
        "http_status": status,
        "error_class": error_class,
        "sample_message": text,
        "sample_thread_id": thread,
        "details_json": _bounded_details(details),
        "occurrence_count": 1,
        "first_seen_at": seen_at,
        "last_seen_at": seen_at,
    }


def write_alerts(connection: sqlite3.Connection, alerts: list[dict]) -> int:
    """Insert or advance each alert; return the number of new fingerprints."""
    existing = connection.execute("SELECT count(*) FROM ui_error_alerts").fetchone()[0]
    connection.executemany(
        """
        INSERT INTO ui_error_alerts (fingerprint, source, severity, route, http_method, http_status, error_class,
            sample_message, sample_thread_id, details_json, occurrence_count, first_seen_at, last_seen_at)
        VALUES (:fingerprint, :source, :severity, :route, :http_method, :http_status, :error_class,
            :sample_message, :sample_thread_id, :details_json, :occurrence_count, :first_seen_at, :last_seen_at)
        ON CONFLICT(fingerprint) DO UPDATE SET
            occurrence_count = occurrence_count + excluded.occurrence_count,
            last_seen_at = max(last_seen_at, excluded.last_seen_at),
            -- A triage decision is authoritative for the severity of its fingerprint.
            severity = CASE WHEN triaged_at IS NULL THEN excluded.severity ELSE severity END,
            http_method = COALESCE(excluded.http_method, http_method),
            http_status = COALESCE(excluded.http_status, http_status),
            sample_message = excluded.sample_message,
            sample_thread_id = COALESCE(excluded.sample_thread_id, sample_thread_id),
            details_json = COALESCE(excluded.details_json, details_json)
        """,
        alerts,
    )
    return connection.execute("SELECT count(*) FROM ui_error_alerts").fetchone()[0] - existing


def prune(connection: sqlite3.Connection, now: float) -> None:
    """Enforce the retention bounds; triaged and least recent alerts leave first."""
    connection.execute("DELETE FROM ui_error_alerts WHERE last_seen_at < ?", (now - RETAINED_SECONDS,))
    connection.execute(
        """
        DELETE FROM ui_error_alerts WHERE fingerprint IN (
            SELECT fingerprint FROM ui_error_alerts
            ORDER BY (triaged_at IS NULL OR last_seen_at > triaged_at) DESC, last_seen_at DESC
            LIMIT -1 OFFSET ?)
        """,
        (RETAINED_ROWS,),
    )


def record_provider_notice(store, thread_id, error_class):
    # Provider text can contain account details or credentials. Save the
    # diagnostic category and thread, while the transcript keeps the banner.
    message = {
        "ProviderQuotaExceeded": "The provider ended the turn at its quota or rate limit.",
        "ProviderAuthenticationError": "The provider ended the turn because authentication failed.",
        "ProviderUnavailable": "The provider ended the turn because its service was unavailable.",
    }[error_class]
    now = store.clock()
    alert = build_alert(source="provider_turn", route="/api/browser/sessions/{id}/turns",
                        error_class=error_class, message=message, thread_id=thread_id, seen_at=now)
    try:
        with store.database_operation("ui_error_alerts.provider_notice", priority="background"), store._connection() as db:
            if write_alerts(db, [alert]):
                prune(db, now)
    except sqlite3.Error:
        _LOGGER.warning("Could not record a provider turn notice.", exc_info=True)


class UiErrorAlertLedger:
    """Accept reports without delaying, or failing, the request that raised them."""

    def __init__(self, store, *, clock=time.time, write_interval: float = 0.5):
        self.store = store
        self.clock = clock
        self.write_interval = write_interval
        self._condition = threading.Condition()
        self._pending: dict[str, dict] = {}
        self._worker: threading.Thread | None = None
        self._closed = False
        self._pruned_at = 0.0

    def report(self, **fields) -> bool:
        """Accept one alert for recording. False when it was not accepted."""
        try:
            alert = build_alert(seen_at=self.clock(), **fields)
            with self._condition:
                if self._closed:
                    return False
                pending = self._pending.get(alert["fingerprint"])
                if pending is not None:
                    alert["occurrence_count"] += pending["occurrence_count"]
                    alert["first_seen_at"] = pending["first_seen_at"]
                elif len(self._pending) >= MAXIMUM_PENDING_FINGERPRINTS:
                    return False
                self._pending[alert["fingerprint"]] = alert
                if self._worker is None:
                    self._worker = threading.Thread(target=self._drain, name="ui-error-alerts", daemon=True)
                    self._worker.start()
            return True
        except Exception:  # noqa: BLE001 -- recording must never break the response.
            _LOGGER.debug("An interface error alert was not recorded.", exc_info=True)
            return False

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until every accepted alert has been written or abandoned."""
        with self._condition:
            return self._condition.wait_for(lambda: self._worker is None and not self._pending, timeout=timeout)

    def close(self, timeout: float = 3.0) -> None:
        """Refuse further alerts and write those already accepted.

        The server that owns this ledger closes it before its store, so no
        write follows the shutdown.
        """
        with self._condition:
            self._closed = True
            self._condition.notify_all()
            self._condition.wait_for(lambda: self._worker is None, timeout=timeout)

    def _drain(self) -> None:
        while True:
            with self._condition:
                batch, self._pending = list(self._pending.values()), {}
                if not batch:
                    self._worker = None
                    self._condition.notify_all()
                    return
            self._write(batch)
            # One transaction per interval bounds the writes a repeating failure
            # can cause. Closing ends the wait, and the remainder is written at once.
            with self._condition:
                self._condition.wait_for(lambda: self._closed, timeout=self.write_interval)

    def _write(self, batch: list[dict]) -> None:
        try:
            now = self.clock()
            with self.store.database_operation("ui_error_alerts.record", priority="background"), \
                    self.store.connection_timeout(2000), self.store._connection() as connection:
                inserted = write_alerts(connection, batch)
                if inserted or now - self._pruned_at >= 3600:
                    prune(connection, now)
                    self._pruned_at = now
        except Exception:  # noqa: BLE001 -- a busy or closed database abandons the batch.
            _LOGGER.debug("Interface error alerts were not written.", exc_info=True)


def client_report(ledger: UiErrorAlertLedger, body: dict) -> dict:
    """Accept an alert the web interface raised without a recorded server error."""
    source = body.get("source")
    if source not in CLIENT_SOURCES:
        raise CoordinationError("Alert source must be client_toast or client_exception.")
    message = body.get("message")
    if not isinstance(message, str) or not message.strip():
        raise CoordinationError("An alert needs a message.")
    details = body.get("details") if isinstance(body.get("details"), dict) else None
    status = body.get("http_status")
    if status in (401, 403):
        # Pairing and change-token refusals are gates; the server keeps none of them either.
        return {"recorded": False}
    accepted = ledger.report(
        source=source, route=body.get("route") if isinstance(body.get("route"), str) else "",
        error_class=body.get("error_class") if isinstance(body.get("error_class"), str) else "Error",
        message=message, http_method=body.get("http_method"), http_status=status if type(status) is int else None,
        thread_id=body.get("thread_id"), details=details)
    return {"recorded": accepted}


def _public(row: sqlite3.Row) -> dict:
    alert = dict(row)
    encoded = alert.pop("details_json")
    try:
        alert["details"] = json.loads(encoded) if encoded else None
    except ValueError:
        alert["details"] = None
    triaged = alert["triaged_at"]
    alert["untriaged"] = triaged is None or alert["last_seen_at"] > triaged
    return alert


def list_alerts(store, *, untriaged: bool = False, severity: str = "all", limit: int = 50) -> dict:
    if severity not in (*SEVERITIES, "all"):
        raise CoordinationError("Severity must be defect, validation, busy or all.")
    if type(limit) is not int or not 1 <= limit <= RETAINED_ROWS:
        raise CoordinationError(f"Limit must be between 1 and {RETAINED_ROWS}.")
    conditions, values = [], []
    if untriaged:
        conditions.append("(triaged_at IS NULL OR last_seen_at > triaged_at)")
    if severity != "all":
        conditions.append("severity = ?")
        values.append(severity)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with store.reading(), store._connection() as connection:
        rows = connection.execute(
            "SELECT * FROM ui_error_alerts" + where + " ORDER BY last_seen_at DESC, fingerprint LIMIT ?",
            (*values, limit)).fetchall()
        matching = connection.execute("SELECT count(*) FROM ui_error_alerts" + where, values).fetchone()[0]
        untriaged_defects = connection.execute(
            "SELECT count(*) FROM ui_error_alerts WHERE severity = 'defect' "
            "AND (triaged_at IS NULL OR last_seen_at > triaged_at)").fetchone()[0]
    return {"alerts": [_public(row) for row in rows], "matching": matching, "untriaged_defects": untriaged_defects}


def acknowledge(store, reference: str, *, note: str, triaged_by: str | None = None,
                severity: str | None = None, clock=time.time) -> dict:
    """Record the triage of one alert, named by its fingerprint or a unique prefix of it."""
    if not isinstance(reference, str) or not re.fullmatch(r"[0-9a-f]{6,64}", reference):
        raise CoordinationError("Name the alert by its fingerprint, or by at least 6 characters of it.")
    if not isinstance(note, str) or not note.strip():
        raise CoordinationError("Supply --note with the triage outcome.")
    if severity is not None and severity not in SEVERITIES:
        raise CoordinationError("Reclassified severity must be defect, validation or busy.")
    with store.database_operation("ui_error_alerts.acknowledge", priority="background"), store._connection() as connection:
        matches = connection.execute(
            "SELECT fingerprint FROM ui_error_alerts WHERE substr(fingerprint, 1, ?) = ? LIMIT 2",
            (len(reference), reference)).fetchall()
        if not matches:
            raise CoordinationError("No interface error alert has that fingerprint.")
        if len(matches) > 1:
            raise CoordinationError("More than one alert matches that prefix. Supply the complete fingerprint.")
        connection.execute(
            "UPDATE ui_error_alerts SET triaged_at = ?, triaged_by = ?, resolution_note = ?, "
            "severity = COALESCE(?, severity) WHERE fingerprint = ?",
            (clock(), (triaged_by or "")[:200] or None, note.strip()[:2000], severity, matches[0]["fingerprint"]))
        row = connection.execute("SELECT * FROM ui_error_alerts WHERE fingerprint = ?",
                                 (matches[0]["fingerprint"],)).fetchone()
    return _public(row)
