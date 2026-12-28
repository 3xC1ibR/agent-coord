"""Bounded discovery of durable conversations backed by isolated search.sqlite3.

The runtime tracks changed conversation IDs transactionally in state.sqlite3.
Searches read context in query-only mode. Finalized turn prose
is queried from ``<db_dir>/search.sqlite3`` via FTS5 trigram + ``bm25()``.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from functools import lru_cache
import hashlib
import heapq
import json
import math
import threading
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import quote, urlencode

from .history_persistence import decode_history
from .history_window import messages, turn_messages
from .organization import UNSET
from .store import CoordinationError
from .threads import project_root

_SPACE = "".join(chr(code) for code in range(sys.maxunicode + 1) if chr(code).isspace()) if False else ""
import sys as _sys  # noqa: E402
_SPACE = "".join(chr(code) for code in range(_sys.maxunicode + 1) if chr(code).isspace())
_SCALE = 4503599627370496  # 2**52
_MEASURE_BATCH = 24
_CONTEXT_WEIGHTS = {"title": 3, "summary": 1, "request": 1}


def _cursor(value, fingerprint: str) -> dict:
    try:
        if not isinstance(value, str) or len(value) > 2048:
            raise ValueError()
        data = json.loads(base64.b64decode(value, altchars=b"-_", validate=True))
        if (
            data["v"] != 1
            or data["query"] != fingerprint
            or type(data["score"]) is not int
            or data["score"] < 1
            or type(data["time"]) not in (int, float)
            or not math.isfinite(data["time"])
            or not isinstance(data["id"], str)
            or not 0 < len(data["id"]) <= 200
        ):
            raise ValueError()
        return data
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise CoordinationError("Invalid search cursor or changed query/filters. Start a new search.") from None


def _match_span(folded: str, terms: list[str], phrase: str):
    if phrase and (position := folded.find(phrase)) >= 0:
        return position, position + len(phrase)
    positions = [(folded.find(term), i) for i, term in enumerate(terms)]
    if not positions or any(position < 0 for position, _ in positions):
        return None
    heapq.heapify(positions)
    right = max(position + len(terms[i]) for position, i in positions)
    best = (positions[0][0], right)
    while positions:
        left, i = heapq.heappop(positions)
        if right - left < best[1] - best[0]:
            best = (left, right)
        following = folded.find(terms[i], left + 1)
        if following < 0:
            break
        heapq.heappush(positions, (following, i))
        right = max(right, following + len(terms[i]))
    return best


def _normalize(value: str | None) -> str:
    return " ".join((value or "").casefold().split())


@lru_cache(maxsize=4096)
def _folded_context(
    title_val: str,
    domain_val: str,
    summary_val: str,
    request_val: str,
    artifacts_val: str,
) -> dict[str, str]:
    return {
        "title": _normalize(title_val),
        "domain": _normalize(domain_val),
        "summary": _normalize(summary_val),
        "request": _normalize(request_val),
        "artifacts": _normalize(artifacts_val),
    }


@lru_cache(maxsize=16384)
def _relevance_folded_cached(folded: str, terms_key: tuple[str, ...], phrase: str) -> int:
    span = _match_span(folded, list(terms_key), phrase)
    if span is None:
        return 0
    gap = max(0, span[1] - span[0] - sum(map(len, terms_key)))
    return 1 + max(0, 24 - gap // 8) + 32 * (phrase in folded) + 16 * (folded == phrase)


def _relevance_folded(folded: str, terms: list[str], phrase: str) -> int:
    return _relevance_folded_cached(folded, tuple(terms), phrase)


def _relevance(value: str | None, terms: list[str], phrase: str) -> int:
    return _relevance_folded_cached(_normalize(value), tuple(terms), phrase)


@lru_cache(maxsize=16384)
def _score_context_fields(
    title_val: str,
    domain_val: str,
    summary_val: str,
    request_val: str,
    artifacts_val: str,
    terms_key: tuple[str, ...],
    phrase: str,
) -> tuple[bool, int]:
    folded_fields = _folded_context(title_val, domain_val, summary_val, request_val, artifacts_val)
    if not all(any(term in val for val in folded_fields.values()) for term in terms_key):
        return False, 0
    context_score = 0
    for term in terms_key:
        context_score += (
            8 * (term in folded_fields["title"])
            + 6 * (term in folded_fields["domain"])
            + 4 * (term in folded_fields["summary"])
            + 2 * (term in folded_fields["request"])
            + 1 * (term in folded_fields["artifacts"])
        )
    context_score += (
        3 * _relevance_folded_cached(folded_fields["title"], terms_key, phrase)
        + _relevance_folded_cached(folded_fields["summary"], terms_key, phrase)
        + _relevance_folded_cached(folded_fields["request"], terms_key, phrase)
    )
    return True, context_score


def _snippet(value: str | None, terms: list[str], limit: int, phrase: str | None = None) -> str:
    value = " ".join((value or "").split())
    folded = value.casefold()
    span = _match_span(folded, terms, phrase or " ".join(terms))
    position = min((folded.find(term) for term in terms if term in folded), default=0)
    position, end = span or (position, position)
    if len(folded) != len(value):
        offset = 0
        original_position = None
        for index, char in enumerate(value):
            if original_position is None and offset + len(char.casefold()) > position:
                original_position = index
            if offset >= end:
                end = index
                break
            offset += len(char.casefold())
        else:
            end = len(value)
        position = original_position if original_position is not None else position
    start = max(0, position - limit // 4)
    if end - position <= limit:
        start = max(start, end - limit)
    return ("…" if start else "") + value[start : start + limit] + ("…" if len(value) > start + limit else "")


def _matching_message(messages: tuple, match: dict, terms: list[str], phrase: str) -> tuple | None:
    """The message among a saved turn's messages that best explains an indexed match.

    The index joins a turn's messages by role, so its keywords can be spread over several
    messages; the one holding the most keywords then represents the match.
    """
    best = None
    for message in messages:
        if message[0] != match["turn_id"] or message[2] != match["role"]:
            continue
        folded = _normalize(message[4])
        rank = (sum(term in folded for term in terms), _relevance_folded(folded, terms, phrase))
        if rank[0] and (best is None or rank > best[0]):
            best = (rank, message)
    return best[1] if best else None


def _locate_messages(store, matches: dict[str, list[dict]], terms: list[str], phrase: str) -> dict[str, list[dict]]:
    """Give each conversation's indexed matches the identity, time and text of their saved messages.

    The index holds one entry for each turn and role. A match whose saved turn cannot be
    read keeps its place without an item, and its link opens the conversation.
    """
    wanted = {thread_id: sorted({match["turn_seq"] for match in found if not match.get("item_id")})
              for thread_id, found in matches.items()}
    wanted = {thread_id: positions for thread_id, positions in wanted.items() if positions}
    if not wanted:
        return matches
    try:
        turns = store.transcripts.read_turn_messages(wanted)
    except (OSError, ValueError, sqlite3.Error):
        turns = {}
    located = {}
    for thread_id, found in matches.items():
        saved = turns.get(thread_id, {})
        located[thread_id] = entries = []
        for match in found:
            messages = () if match.get("item_id") else saved.get(match["turn_seq"], ())
            message = _matching_message(messages, match, terms, phrase)
            if message is not None:
                match = {**match, "item_id": message[1], "timestamp": message[3], "excerpt": message[4]}
            entries.append(match)
    return located


def _number(column: str) -> str:
    whole = f"CAST({column} AS INTEGER)"
    fraction = f"(({column} - {whole}) * 4503599627370496.0)"
    return (
        f"CASE typeof({column}) WHEN 'real' THEN json_array({whole}, CAST({fraction} AS INTEGER), "
        f"CAST(({fraction} - CAST({fraction} AS INTEGER)) * 4503599627370496.0 AS INTEGER), "
        f"{column}) ELSE {column} END"
    )


def _decode_number(value):
    if isinstance(value, str) and value.startswith("binary64:"):
        return float.fromhex(value[9:])
    if not isinstance(value, list):
        return value
    whole, fraction, remainder, rendered = value
    exact = whole + (fraction + remainder / _SCALE) / _SCALE
    return exact if math.isclose(exact, rendered, rel_tol=1e-9) else rendered


def _thread_url(database: str, thread_id: str) -> str:
    return "agentcoord://thread/" + quote(thread_id, safe="") + "?" + urlencode({"database": database})


@contextmanager
def _readonly_state_connection(store):
    from .desktop_runtime import _OWNED_DATABASES
    owned = store._database_identity in _OWNED_DATABASES
    while True:
        with store.reading(), store._connection() as db:
            cached_tables = getattr(store, "_search_owned_tables", None) if owned else None
            if cached_tables is not None:
                yield db, cached_tables
                return
            if getattr(store, "_search_org_verified", False):
                names, count_mismatch = db.execute(
                    """SELECT
                        (SELECT json_group_array(name) FROM sqlite_master WHERE type='table' AND name IN
                         ('browser_sessions', 'browser_history', 'browser_inbox_wake', 'thread_turns', 'transcript_heads')),
                        (SELECT COUNT(*) FROM work_threads) != (SELECT COUNT(*) FROM thread_organization)"""
                ).fetchone()
                organization_missing = bool(count_mismatch) and bool(
                    db.execute(
                        """SELECT EXISTS (SELECT 1 FROM work_threads t
                           LEFT JOIN thread_organization o ON o.thread_id=t.thread_id
                           WHERE o.thread_id IS NULL)"""
                    ).fetchone()[0]
                )
            else:
                names, organization_missing = db.execute(
                    """SELECT
                        (SELECT json_group_array(name) FROM sqlite_master WHERE type='table' AND name IN
                         ('browser_sessions', 'browser_history', 'browser_inbox_wake', 'thread_turns', 'transcript_heads')),
                        EXISTS (SELECT 1 FROM work_threads t LEFT JOIN thread_organization o ON o.thread_id=t.thread_id
                                WHERE o.thread_id IS NULL)"""
                ).fetchone()
                if not organization_missing:
                    store._search_org_verified = True
            tables = set(json.loads(names))
            if not organization_missing or store.read_only:
                if owned and not organization_missing and len(tables) == 5:
                    store._search_owned_tables = tables
                yield db, tables
                return
        store.threads.organization.backfill()


def _query_context_entries(db, tables: set[str], thread_ids: list[str] | None = None) -> dict[str, tuple]:
    app_expr = (
        "EXISTS (SELECT 1 FROM browser_sessions b WHERE b.thread_id = t.thread_id)"
        if "browser_sessions" in tables
        else "0"
    )
    if thread_ids is not None:
        if not thread_ids:
            return {}
        rows = db.execute(
            f"""WITH _ids(tid) AS (SELECT value FROM json_each(?))
                SELECT t.thread_id, t.title, t.domain, t.original_request,
                       c.summary, c.next_action,
                       (SELECT group_concat(artifact, char(10)) FROM (
                           SELECT l.label || ' ' || l.target AS artifact
                           FROM thread_links l WHERE l.thread_id = t.thread_id ORDER BY l.id
                       )),
                       MAX(t.created_at, COALESCE(t.turn_started_at, 0), COALESCE(done.completed_at, 0), COALESCE(c.created_at, 0)),
                       w.root, o.repository_id, o.project_id, {app_expr}
                FROM work_threads t
                JOIN _ids ids ON ids.tid = t.thread_id
                JOIN sessions s ON s.session_id = t.thread_id
                JOIN work_projects w ON w.id = t.project_id
                JOIN thread_organization o ON o.thread_id = t.thread_id
                LEFT JOIN thread_checkpoints c ON c.id =
                    (SELECT MAX(id) FROM thread_checkpoints WHERE thread_id = t.thread_id)
                LEFT JOIN turn_completions done ON done.id =
                    (SELECT MAX(id) FROM turn_completions WHERE thread_id = t.thread_id)""",
            (json.dumps(sorted(thread_ids)),),
        ).fetchall()
    else:
        rows = db.execute(
            f"""WITH _cp_max AS (SELECT thread_id, MAX(id) AS max_id FROM thread_checkpoints GROUP BY thread_id),
                     _done_max AS (SELECT thread_id, MAX(id) AS max_id FROM turn_completions GROUP BY thread_id),
                     _tl AS (
                         SELECT thread_id, group_concat(artifact, char(10)) AS artifacts
                         FROM (SELECT thread_id, label || ' ' || target AS artifact FROM thread_links ORDER BY thread_id, id)
                         GROUP BY thread_id
                     )
                SELECT t.thread_id, t.title, t.domain, t.original_request,
                       c0.summary, c0.next_action, tl.artifacts,
                       MAX(t.created_at, COALESCE(t.turn_started_at, 0), COALESCE(d0.completed_at, 0), COALESCE(c0.created_at, 0)),
                       w.root, o.repository_id, o.project_id, {app_expr}
                FROM work_threads t
                JOIN sessions s ON s.session_id = t.thread_id
                JOIN work_projects w ON w.id = t.project_id
                JOIN thread_organization o ON o.thread_id = t.thread_id
                LEFT JOIN _cp_max cm ON cm.thread_id = t.thread_id
                LEFT JOIN thread_checkpoints c0 ON c0.id = cm.max_id
                LEFT JOIN _done_max dm ON dm.thread_id = t.thread_id
                LEFT JOIN turn_completions d0 ON d0.id = dm.max_id
                LEFT JOIN _tl tl ON tl.thread_id = t.thread_id"""
        ).fetchall()

    entries: dict[str, tuple] = {}
    for row in rows:
        tid, title, domain, req, summary, next_act, artifacts, last_work, w_root, repo_id, proj_id, is_app = row
        raw_ctx = " ".join(
            part for part in (title, domain, req, summary, next_act, artifacts) if part
        )
        entries[tid] = (
            tid,
            title,
            domain,
            req,
            summary,
            next_act,
            artifacts,
            last_work,
            w_root,
            repo_id,
            proj_id,
            bool(is_app),
            raw_ctx.lower(),
            not raw_ctx.isascii(),
        )
    return entries


class ContextIndex:
    """One latest change per conversation, including removals, shared by all DB writers.

    Readers use the same SQLite snapshot for the revision, context and results
    page. Published dictionaries are never mutated. Writers take no Python lock.
    """

    def __init__(self, db):
        self.lock = threading.Lock()
        self.entries = None
        self.revision = 0
        db.execute("""CREATE TABLE IF NOT EXISTS search_context_revisions (
            revision INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL UNIQUE
        )""")
        # Only inputs to _query_context_entries belong here. Status, placement
        # labels and other display fields are hydrated for each results page.
        for table, columns in (
            ("work_threads", "thread_id project_id title domain original_request created_at turn_started_at"),
            ("thread_organization", "thread_id repository_id project_id"),
            ("thread_links", "thread_id id label target"),
            ("thread_checkpoints", "thread_id id summary next_action created_at"),
            ("turn_completions", "thread_id id completed_at"),
            ("sessions", "session_id"),
            ("browser_sessions", "thread_id"),
            ("work_projects", "id root"),
        ):
            fields = columns.split()
            key = fields[0]
            changed = " OR ".join(f"OLD.{name} IS NOT NEW.{name}" for name in fields)
            for action, event, sources in (
                ("insert", "INSERT", ["NEW"]),
                ("delete", "DELETE", ["OLD"]),
                ("update", f"UPDATE OF {', '.join(fields)}", ["OLD", "NEW"]),
            ):
                statements = []
                for source in sources:
                    condition = ""
                    if source == "OLD" and action == "update":
                        condition = f" AND OLD.{key} IS NOT NEW.{key}"
                    if table == "work_projects":
                        rows = f"SELECT thread_id FROM work_threads WHERE project_id = {source}.id"
                    else:
                        rows = f"SELECT {source}.{key} WHERE 1"
                    statements.append(f"""INSERT INTO search_context_revisions(thread_id)
                        {rows}{condition} ON CONFLICT(thread_id) DO UPDATE SET revision=excluded.revision;""")
                when = f"WHEN {changed}" if action == "update" else ""
                db.execute(f"""CREATE TRIGGER IF NOT EXISTS search_context_{table}_{action}
                    AFTER {event} ON {table} {when} BEGIN {' '.join(statements)} END""")

    def snapshot(self, db, tables):
        with self.lock:
            revision = db.execute("SELECT COALESCE(MAX(revision), 0) FROM search_context_revisions").fetchone()[0]
            if revision < self.revision:
                # An older read transaction must not replace a newer snapshot.
                return _query_context_entries(db, tables)
            if self.entries is None:
                entries = _query_context_entries(db, tables)
            elif revision == self.revision:
                return self.entries
            else:
                changed = [row[0] for row in db.execute(
                    "SELECT thread_id FROM search_context_revisions WHERE revision > ?", (self.revision,)
                )]
                entries = self.entries.copy()
                for tid in changed:
                    entries.pop(tid, None)
                entries.update(_query_context_entries(db, tables, changed))
            self.entries, self.revision = entries, revision
            return entries


def _load_context_snapshot(store, db, tables):
    index = getattr(store, "search_context", None)
    return index.snapshot(db, tables) if index is not None else _query_context_entries(db, tables)


def prepare_search(store, stopped):
    # Do not hold a WAL snapshot while walking the transcript directory.
    with _readonly_state_connection(store) as (db, tables):
        db.execute("BEGIN")
        try:
            _load_context_snapshot(store, db, tables)
        finally:
            db.rollback()
        if not stopped():
            store.transcripts.coverage_sets(db, tables, store.search_store, stopped=stopped)


def _sync_unindexed_histories(store, db, tables: set[str], scope_ids: list[str]) -> tuple[set[str], set[str], dict[str, list[tuple]]]:
    """Ensure finalized turns in scope are indexed in search.sqlite3; return coverage & live in-progress hits."""
    search = store.search_store
    tstore = store.transcripts
    if search._pending_tasks > 0 and tstore._saved_threads is None:
        search.flush(timeout=0.02)
    saved_ids: set[str] = set()
    partial_ids: set[str] = set()
    live_prose: dict[str, list[tuple]] = {}
    if not scope_ids:
        return saved_ids, partial_ids, live_prose

    all_saved, all_partial = tstore.coverage_sets(db, tables, search)
    scope_set = set(scope_ids)
    saved_ids = all_saved & scope_set
    partial_ids = all_partial & scope_set

    # Legacy fallback for unmigrated browser_history rows in standalone tests.
    from .desktop_runtime import _OWNED_DATABASES
    owned = store._database_identity in _OWNED_DATABASES
    if "browser_history" in tables and not (owned and getattr(store, "_search_legacy_history_empty", False)):
        has_legacy = db.execute("SELECT 1 FROM browser_history LIMIT 1").fetchone() is not None
        if not has_legacy and owned:
            store._search_legacy_history_empty = True
    else:
        has_legacy = False
    if has_legacy:
        remaining = [tid for tid in scope_ids if tid not in saved_ids and tid not in partial_ids]
        if remaining:
            indexed_ids = search.indexed_thread_ids()
            legacy_rows = db.execute(
                """SELECT thread_id, history_json FROM browser_history
                   WHERE thread_id IN (SELECT value FROM json_each(?))""",
                (json.dumps(remaining),),
            ).fetchall()
            for row in legacy_rows:
                tid = row["thread_id"]
                try:
                    history = decode_history(row["history_json"], db=db)
                except Exception:
                    partial_ids.add(tid)
                    continue
                if not isinstance(history, dict):
                    partial_ids.add(tid)
                    continue
                if history.get("historyUnavailable"):
                    partial_ids.add(tid)
                else:
                    saved_ids.add(tid)
                turns = history.get("turns") or []
                finalized_pairs = []
                for seq, turn in enumerate(turns):
                    if not isinstance(turn, dict):
                        continue
                    if turn.get("status") == "inProgress":
                        live_prose.setdefault(tid, []).extend(turn_messages(turn, seq))
                    elif tid not in indexed_ids:
                        finalized_pairs.append((seq, turn))
                if finalized_pairs:
                    search.index_turns_sync(tid, finalized_pairs)

    return saved_ids, partial_ids, live_prose


def search_threads(
    store,
    query: str,
    *,
    limit: int = 10,
    cursor: str | None = None,
    cwd: str | None = None,
    repository_id=UNSET,
    project_id=UNSET,
    app_only: bool = False,
    source: str = "all",
    my_messages: bool = False,
    thread_ids=None,
    schedule_index=None,
    snapshot_dirty: bool = False,
    resident_live_turns: dict[str, dict] | None = None,
) -> dict[str, Any]:
    del schedule_index, snapshot_dirty
    if not isinstance(query, str) or not query.strip() or len(query) > 500:
        raise CoordinationError("Search query must contain 1–500 characters.")
    terms = list(dict.fromkeys(query.casefold().split()))
    phrase = " ".join(query.casefold().split())
    if len(terms) > 10:
        raise CoordinationError("Search with at most 10 keywords.")
    if type(limit) is not int or not 1 <= limit <= 50:
        raise CoordinationError("Search limit must be between 1 and 50.")
    if source not in {"all", "context", "messages"}:
        raise CoordinationError("Search source must be all, context, or messages.")
    if my_messages:
        source = "messages"
    workspace = project_root(cwd) if cwd is not None else None
    filters: dict[str, Any] = {
        "ranking": 3,
        "terms": terms,
        "phrase": phrase,
        "cwd": workspace,
        "app_only": bool(app_only),
        "source": source,
        "my_messages": bool(my_messages),
        "thread_ids": sorted(thread_ids) if thread_ids is not None else None,
    }
    filters.update(
        {key: value for key, value in (("repository", repository_id), ("project", project_id)) if value is not UNSET}
    )
    fingerprint = hashlib.sha256(json.dumps(filters, sort_keys=True).encode()).hexdigest()
    after_data = _cursor(cursor, fingerprint) if cursor is not None else None
    after = (after_data["score"], after_data["time"], after_data["id"]) if after_data else None

    use_context = source != "messages"
    use_messages = source != "context"

    has_scope_filter = bool(
        thread_ids is not None
        or workspace is not None
        or repository_id is not UNSET
        or project_id is not UNSET
        or app_only
    )

    with store._writer.measure_request("search.query"), _readonly_state_connection(store) as (db, tables):
        app_expr = (
            "EXISTS (SELECT 1 FROM browser_sessions b WHERE b.thread_id = t.thread_id)"
            if "browser_sessions" in tables
            else "0"
        )
        db.execute("BEGIN")
        try:
            all_entries = _load_context_snapshot(store, db, tables)
            if not has_scope_filter:
                in_scope_entries = list(all_entries.values())
                scope_ids = list(all_entries)
                scope_set = set(all_entries)
            else:
                allowed_tids = set(thread_ids) if thread_ids is not None else None
                in_scope_entries = [
                    entry
                    for entry in all_entries.values()
                    if (allowed_tids is None or entry[0] in allowed_tids)
                    and (workspace is None or entry[8] == workspace)
                    and (repository_id is UNSET or entry[9] == repository_id)
                    and (project_id is UNSET or entry[10] == project_id)
                    and (not app_only or entry[11])
                ]
                scope_ids = [entry[0] for entry in in_scope_entries]
                scope_set = set(scope_ids)

            saved_ids, partial_ids, live_prose = _sync_unindexed_histories(store, db, tables, scope_ids)

            if resident_live_turns:
                for tid, turn in resident_live_turns.items():
                    if tid in scope_set and isinstance(turn, dict):
                        live_prose.setdefault(tid, []).extend(turn_messages(turn, 0))
                        if tid not in saved_ids:
                            saved_ids.add(tid)

            message_hits: dict[str, list[dict[str, Any]]] = {}
            if use_messages and scope_ids:
                raw_hits = store.search_store.search_messages(
                    terms,
                    user_only=my_messages,
                    thread_ids=scope_ids if has_scope_filter else None,
                )
                message_hits = {tid: hits for tid, hits in raw_hits.items() if tid in scope_set}
                for tid, items_list in live_prose.items():
                    for pos, (turn_id, item_id, role, stamp, text, folded) in enumerate(items_list):
                        if my_messages and role != "user":
                            continue
                        if all(term in folded for term in terms):
                            message_hits.setdefault(tid, []).append(
                                {
                                    "turn_seq": 1_000_000 + pos,
                                    "turn_id": turn_id,
                                    "item_id": item_id,
                                    "role": role,
                                    "timestamp": stamp,
                                    "excerpt": text[:320],
                                    "folded_body": _normalize(text),
                                    "bm25_score": 1.0,
                                }
                            )

            terms_key = tuple(terms)
            ascii_terms = all(term.isascii() for term in terms_key)
            if not scope_ids:
                candidate_tids = []
            elif not use_context:
                candidate_tids = [tid for tid in message_hits if tid in scope_set]
            elif ascii_terms:
                candidate_tids = [
                    entry[0]
                    for entry in in_scope_entries
                    if entry[0] in message_hits or entry[13] or all(term in entry[12] for term in terms_key)
                ]
            else:
                candidate_tids = scope_ids

            candidates = []
            for tid in candidate_tids:
                srow = all_entries[tid]
                context_matched = False
                context_score = 0
                if use_context:
                    title_val = srow[1] or ""
                    domain_val = srow[2] or ""
                    summary_val = ((srow[4] or "") + " " + (srow[5] or "")).strip()
                    request_val = srow[3] or ""
                    artifacts_val = srow[6] or ""
                    context_matched, context_score = _score_context_fields(
                        title_val, domain_val, summary_val, request_val, artifacts_val, terms_key, phrase
                    )

                thread_messages = message_hits.get(tid, []) if use_messages else []
                message_matched = bool(thread_messages)
                matched = (
                    context_matched
                    if source == "context"
                    else message_matched
                    if source == "messages"
                    else (context_matched or message_matched)
                )
                if not matched:
                    continue

                msg_score = 0
                ranked_matches = []
                if thread_messages:
                    for hit in thread_messages:
                        rel = _relevance_folded_cached(hit["folded_body"], terms_key, phrase)
                        bm25_bonus = min(16, max(0, int(round(hit["bm25_score"]))))
                        hit_score = max(1, rel + bm25_bonus)
                        msg_score = max(msg_score, hit_score)
                        ranked_matches.append((hit_score, hit["turn_seq"], hit))

                total_score = max(1, context_score + msg_score)
                last_work_at = _decode_number(srow[7])
                key = (total_score, last_work_at, tid)
                if after is not None and key >= after:
                    continue
                candidates.append((key, tid, context_matched, ranked_matches))

            candidates.sort(key=lambda entry: entry[0], reverse=True)
            selected = candidates[: limit + 1]
            page = selected[:limit]

            if page:
                page_tids = [tid for _, tid, _, _ in page]
                page_ids_json = json.dumps(page_tids)
                packed_rows = db.execute(
                    f"""WITH _page_ids(tid) AS (SELECT value FROM json_each(?))
                        SELECT COALESCE(json_group_array(json_array(
                               t.thread_id, t.title, t.domain, t.original_request, t.attention,
                               s.client, s.cwd, s.turn_active,
                               o.repository_id, r.name,
                               o.project_id, p.name,
                               c.phase, c.summary, c.next_action, c.next_actor,
                               c.created_at,
                               {app_expr},
                               c.id, c.context_lifecycle_json,
                               c.context_lifecycle_turn_key IS NOT t.turn_key,
                               done.status,
                               MAX(t.created_at, COALESCE(t.turn_started_at, 0), COALESCE(done.completed_at, 0), COALESCE(c.created_at, 0)),
                               NULL,
                               {"bw.thread_id IS NOT NULL, bw.paused, bw.error" if "browser_inbox_wake" in tables else "0, NULL, NULL"}
                           )), '[]')
                        FROM work_threads t
                        JOIN _page_ids pids ON pids.tid = t.thread_id
                        JOIN sessions s ON s.session_id = t.thread_id
                        JOIN work_projects w ON w.id = t.project_id
                        JOIN thread_organization o ON o.thread_id = t.thread_id
                        LEFT JOIN work_repositories r ON r.id = o.repository_id
                        LEFT JOIN named_projects p ON p.id = o.project_id
                        LEFT JOIN thread_checkpoints c ON c.id =
                            (SELECT MAX(id) FROM thread_checkpoints WHERE thread_id = t.thread_id)
                        LEFT JOIN turn_completions done ON done.id =
                            (SELECT MAX(id) FROM turn_completions WHERE thread_id = t.thread_id)
                        {"LEFT JOIN browser_inbox_wake bw ON bw.thread_id = t.thread_id" if "browser_inbox_wake" in tables else ""}""",
                    (page_ids_json,),
                ).fetchone()[0]
                decoded_rows = json.loads(packed_rows)
            else:
                decoded_rows = []
        finally:
            db.rollback()

    _KEYS = (
        "thread_id", "title", "domain", "original_request", "attention",
        "client", "cwd", "turn_active",
        "repository_id", "repository_name",
        "project_id", "project_name",
        "phase", "summary", "next_action", "next_actor",
        "checkpoint_at",
        "app_conversation",
        "lifecycle_id", "context_lifecycle_json",
        "lifecycle_stale",
        "last_turn_status",
        "last_work_at",
        "artifacts",
        "wake_exists", "wake_paused", "wake_error",
    )
    scope_by_id = {vals[0]: dict(zip(_KEYS, vals)) for vals in decoded_rows}

    coverage = {
        "threads": len(scope_ids),
        "saved_histories": len(saved_ids),
        "partial_histories": len(partial_ids),
        "missing_histories": len(scope_ids) - len(saved_ids) - len(partial_ids),
        "scope": "Registered threads and saved message history; external provider transcripts are not searched.",
    }

    database = hashlib.sha256(str(store.database_path.resolve()).encode()).hexdigest()[:24]
    displayed = _locate_messages(store, {
        tid: [match for _, _, match in sorted(ranked_matches, key=lambda entry: entry[:2], reverse=True)[:3]]
        for _, tid, _, ranked_matches in page
    }, terms, phrase)
    items = []
    for (score, last_work_at, _), tid, context_matched, ranked_matches in page:
        row = scope_by_id[tid]
        item: dict[str, Any] = {
            "thread_id": tid,
            "title": row["title"],
            "attention": row["attention"],
            "original_request": _snippet(row["original_request"], terms, 240),
            "client": row["client"],
            "cwd": row["cwd"],
            "turn_active": bool(row["turn_active"]),
            "repository_id": row["repository_id"],
            "repository_name": row["repository_name"],
            "project_id": row["project_id"],
            "project_name": row["project_name"],
            "phase": row["phase"],
            "summary": _snippet(row["summary"], terms, 320),
            "next_action": _snippet(row["next_action"], terms, 160),
            "next_actor": row["next_actor"],
            "checkpoint_at": _decode_number(row["checkpoint_at"]),
            "app_conversation": bool(row["app_conversation"]),
            "context_match": bool(context_matched and source != "messages"),
            "last_turn_status": row["last_turn_status"],
            "last_work_at": last_work_at,
            "score": score,
        }
        if row["context_lifecycle_json"] is not None:
            report = json.loads(row["context_lifecycle_json"])
            item["context_lifecycle"] = {
                "checkpoint_id": row["lifecycle_id"],
                "stale": bool(row["lifecycle_stale"]),
                **{k: report[k] for k in ("recommendation", "reason", "reuse_for", "fresh_for")},
            }
        thread_url = _thread_url(database, tid)
        matches_out = []
        for match in displayed[tid]:
            turn_id, item_id = match["turn_id"], match.get("item_id")
            matches_out.append(
                {
                    "turn_id": turn_id,
                    "item_id": item_id,
                    "role": match["role"],
                    "timestamp": match["timestamp"],
                    "excerpt": _snippet(match["excerpt"], terms, 320, phrase),
                    "url": thread_url + ("&" + urlencode({"turn": turn_id, "item": item_id}) if item_id else ""),
                }
            )
        item["matches"] = matches_out
        item["message_count"] = len(ranked_matches)
        item["wake_paused"] = item["wake_pause_reason"] = None
        if item["app_conversation"] and "browser_inbox_wake" in tables:
            paused = bool(row["wake_exists"] and row["wake_paused"])
            item["wake_paused"] = paused
            item["wake_pause_reason"] = _snippet(row["wake_error"], [], 160) if paused else None
        item["url"] = thread_url
        items.append(item)

    next_cursor = None
    if len(selected) > limit:
        (last_score, last_time, last_id), *_ = page[-1]
        next_cursor = base64.urlsafe_b64encode(
            json.dumps(
                {"v": 1, "query": fingerprint, "score": last_score, "time": last_time, "id": last_id},
                separators=(",", ":"),
            ).encode()
        ).decode()
    return {"items": items, "next_cursor": next_cursor, "coverage": coverage}


def search_browser_threads(store, sessions, query):
    """Search one app request's scope within the overview inventory boundary."""
    from .thread_inventory import listed_threads

    scope = query.get("scope", ["all"])[0]
    if scope not in {"all", "all_projects", "current"}:
        raise CoordinationError("Search scope must be all, all_projects, or current.")
    show = query.get("show", ["active"])[0]
    phase = query.get("phase", [""])[0]
    placement = "archived" if show == "archived" else "later" if show == "later" else "now"
    if scope == "current" and (show in {"attention", "completed"} or phase):
        threads = [
            t
            for t in sessions.list_work_threads(archived=show == "archived")
            if t["attention"] == placement
            and (show != "attention" or t["needs_attention"])
            and (show != "completed" or t["work_phase"] == "finished")
        ]
        if phase:
            threads = [t for t in threads if (t["work_phase"] or "new") == phase]
    else:
        with store.reading(), store._connection() as db:
            threads = listed_threads(store.threads, db, sessions.cwd)
        if scope == "current":
            threads = [t for t in threads if t["attention"] == placement]
    if scope == "current":
        for field in ("repository", "project"):
            selected = query.get(field, [""])[0]
            if selected:
                threads = [
                    t
                    for t in threads
                    if t[field + "_id"] == (None if selected == "__none__" else selected)
                ]
    if scope != "all_projects" and "workspace_project_id" in query:
        identity = query["workspace_project_id"][0]
        threads = [t for t in threads if t["workspace_project_id"] == identity]
    elif scope != "all_projects" and "project_cwd" in query:
        directory = query["project_cwd"][0]
        directory = str(Path(directory).expanduser().resolve()) if directory else ""
        threads = [t for t in threads if t["project_cwd"] == directory]

    live_turns: dict[str, dict] = {}
    histories = getattr(sessions, "histories", None)
    lock = getattr(sessions, "lock", None)
    if isinstance(histories, dict) and lock is not None:
        with lock:
            for tid, hist in histories.items():
                turns = hist.get("turns") if isinstance(hist, dict) else None
                if turns and isinstance(turns[-1], dict) and turns[-1].get("status") == "inProgress":
                    live_turns[tid] = dict(turns[-1], items=list(turns[-1].get("items") or []))

    return search_threads(
        store,
        query.get("q", [""])[0],
        limit=20,
        cursor=query.get("cursor", [None])[0],
        my_messages=query.get("my_messages") == ["true"],
        thread_ids=[t["thread_id"] for t in threads],
        resident_live_turns=live_turns or None,
    )


__all__ = ["messages", "search_browser_threads", "search_threads"]
