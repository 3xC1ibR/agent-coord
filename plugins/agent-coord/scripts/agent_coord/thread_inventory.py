"""Per-read inventory data, fetched in batches without a persistent cache."""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict

from .attention import AttentionStore, MODEL, POLICY_VERSION
from .organization import OrganizationStore, app_agent_creators
from .notification_policy import available_owners, prior_responses, uses_prior_receipts


# Paused inbox wakes, with whether an undelivered request is actually waiting.
WAKE_PAUSES = """SELECT w.*, EXISTS (SELECT 1 FROM messages m WHERE m.recipient_session_id = w.thread_id
            AND m.delivered_at IS NULL AND m.classification = 'action_required' AND m.suppressed_at IS NULL)
            AS pending_action FROM browser_inbox_wake w WHERE w.paused = 1"""


def wake_fields(pause):
    """Public recovery boundary. Older pause rows may predate its message identity."""
    pause = dict(pause) if pause else {}
    return {"wake_paused": bool(pause), "wake_pause_reason": pause.get("error"),
            "wake_pause_kind": pause.get("pause_kind"), "wake_message_id": pause.get("wake_message_id")}


def wake_attention_key(thread_id, pause):
    """Identity of one paused inbox as an attention item. A new pause has a new key."""
    return f"wake:{thread_id}:{pause['paused_at'] or pause['error']}"


def wake_acknowledged(thread_id, pause):
    """True when the user dismissed this exact pause. The pause and its queued messages remain."""
    pause = dict(pause)
    return pause.get("acknowledged_key") is not None and pause["acknowledged_key"] == wake_attention_key(thread_id, pause)


def acknowledge_wake(db, thread_id, key):
    """Record a user's dismissal of the displayed paused inbox.

    Dismissal neither resumes the inbox nor delivers its queued messages. A
    pause that changed after it was displayed has another key and stays visible.
    """
    if not has_table(db, "browser_inbox_wake"):
        return False
    pause = db.execute("SELECT * FROM browser_inbox_wake WHERE thread_id = ? AND paused = 1", (thread_id,)).fetchone()
    if pause is None or "acknowledged_key" not in pause.keys() or wake_attention_key(thread_id, pause) != key:
        return False
    db.execute("UPDATE browser_inbox_wake SET acknowledged_key = ? WHERE thread_id = ? AND paused = 1", (key, thread_id))
    return True


def release_settled_delivery_pause(db, thread_id=None):
    """Lift a pause whose only held submission no longer waits.

    A pre_submit pause records that one inbox message was rejected before its
    turn started. Once that message is delivered or withdrawn, the pause holds
    nothing and only reports a fault nobody can act on. A deliberate Stop, a
    supervisor hold, a failed turn and an uncertain submission still hold work
    or await review, and stay. Without a thread, every ended or closed
    conversation is reconciled, for pauses recorded before this rule existed.
    """
    if not has_table(db, "browser_inbox_wake"):
        return 0
    scope, values = ("thread_id = ?", (thread_id,)) if thread_id is not None else ("""(
        thread_id IN (SELECT session_id FROM sessions WHERE ended_at IS NOT NULL)
        OR thread_id IN (SELECT thread_id FROM work_threads WHERE attention = 'archived'))""", ())
    return db.execute(f"""UPDATE browser_inbox_wake SET paused = 0, error = NULL,
        pause_kind = NULL, wake_message_id = NULL, paused_at = NULL, retry_count = 0, retry_at = NULL
        WHERE {scope} AND paused = 1 AND pause_kind = 'pre_submit' AND NOT EXISTS (
            SELECT 1 FROM messages m WHERE m.id = browser_inbox_wake.wake_message_id
            AND m.delivered_at IS NULL AND m.suppressed_at IS NULL)""", values).rowcount


def has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


class ThreadInventory:
    def __init__(self, threads, db, *, archived=False, cards_only=False, thread_ids=None):
        self.threads = threads
        self._explicit_ids = thread_ids is not None
        if self._explicit_ids:
            packed_ids = json.dumps(list(dict.fromkeys(thread_ids)))
            self._where = "t.thread_id IN (SELECT value FROM json_each(?))"
            self.selected = "SELECT value FROM json_each(?)"
            self.params = (packed_ids,)
        else:
            # A literal predicate lets SQLite use the partial open-turn index.
            self._where = "t.attention = 'archived'" if archived else "t.attention IS NOT 'archived'"
            self.selected = "SELECT t.thread_id FROM work_threads t WHERE " + self._where
            self.params = ()
        # Status and placement can change between queries. Keep every batch on
        # one SQLite snapshot; a normal read does not acquire the writer lock.
        writing = db.in_transaction
        if not writing:
            db.execute("BEGIN")
        # Read the optional browser table in one batch on the common app path.
        try:
            self.wake_pauses = {row["thread_id"]: dict(row) for row in db.execute(
                WAKE_PAUSES + " AND w.thread_id IN (" + self.selected + ")", self.params)}
        except sqlite3.OperationalError as error:
            if str(error) != "no such table: browser_inbox_wake":
                raise
            self.wake_pauses = {}  # CLI-only stores need no browser schema.
        self._base(db)
        if any(row["thread_id"] not in self.associations for row in self.rows):
            # Keep even incomplete legacy rows on the same read snapshot.
            # Registration/maintenance owns durable association repair.
            creators = app_agent_creators(db)
            for row in self.rows:
                thread_id = row["thread_id"]
                if thread_id not in self.associations:
                    self.associations[thread_id] = OrganizationStore.projected_association(
                        db, thread_id, row["cwd"], creators=creators)
        # Start from visible threads, then seek each current turn or checkpoint.
        # A provider journal can have years of historical rows for these joins.
        # List cards omit the context lifecycle report. Avoid fetching and
        # decoding that JSON just to discard it at serialization time.
        checkpoint_fields = ("c.id, c.thread_id, c.phase, c.summary, c.next_action, c.next_actor, "
                             "c.session_id, c.turn_id, c.author, c.created_at, c.refreshed_at"
                             if cards_only else "c.*")
        self.latest = {row["thread_id"]: dict(row) for row in db.execute(f"""
            SELECT {checkpoint_fields} FROM work_threads t CROSS JOIN thread_checkpoints c
            ON c.id = (SELECT id FROM thread_checkpoints WHERE thread_id = t.thread_id ORDER BY id DESC LIMIT 1)
            WHERE """ + self._where, self.params)}
        self.notification_contexts = {row["thread_id"]: dict(row) for row in db.execute("""
            SELECT n.* FROM work_threads t CROSS JOIN turn_notification_context n
            ON n.thread_id = t.thread_id AND n.turn_key = t.turn_key
            WHERE """ + self._where, self.params)}
        self.prior_responses = prior_responses(db, (context for thread_id, context in self.notification_contexts.items()
                                                   if uses_prior_receipts(context, self.completions.get(thread_id))))
        self.link_counts = None
        if cards_only:
            self.link_counts = dict(db.execute("SELECT thread_id, COUNT(*) FROM thread_links WHERE thread_id IN ("
                                               + self.selected + ") GROUP BY thread_id", self.params))
        else:
            self.links = defaultdict(list)
            for link in sorted(json.loads(db.execute("""SELECT json_group_array(json_object(
                    'id', id, 'thread_id', thread_id, 'kind', kind, 'label', label,
                    'target', target, 'project_id', project_id))
                    FROM thread_links WHERE thread_id IN (""" + self.selected + ")", self.params).fetchone()[0]),
                    key=lambda link: link["id"]):
                self.links[link["thread_id"]].append(link)
        self.classifications = {}
        if self.prior_responses:
            completion_ids = [p["turn_completion"]["id"] for p in self.prior_responses.values() if p["turn_completion"]]
            for row in db.execute("""SELECT * FROM response_classification_cache WHERE model=? AND policy_version=?
                    AND completion_id IN (SELECT value FROM json_each(?))""", (MODEL, POLICY_VERSION, json.dumps(completion_ids))):
                self.classifications[(row["completion_id"], row["checkpoint_id"], row["model"], row["policy_version"])] = row
        for row in db.execute("""
            SELECT r.* FROM work_threads t
            CROSS JOIN turn_completions c ON c.thread_id = t.thread_id AND c.turn_key = t.turn_key
            CROSS JOIN response_classification_cache r ON r.completion_id = c.id
            WHERE """ + self._where + """ AND r.model = ? AND r.policy_version = ?
        """, (*self.params, MODEL, POLICY_VERSION)):
            self.classifications[(row["completion_id"], row["checkpoint_id"], row["model"], row["policy_version"])] = row

    def _base(self, db):
        # Each join is at most one row per conversation. Reuse the same
        # session, turn and completion lookups instead of transferring each
        # column group separately across SQLite's per-row interpreter handoff.
        from .execution_state import EXECUTION_FIELDS, EXECUTION_JOINS, project_executions
        self.rows = db.execute(self.threads._SELECT +
            " WHERE " + self._where + " ORDER BY t.updated_at DESC, t.thread_id",
            self.params).fetchall()
        rows = db.execute(f"""
            SELECT {EXECUTION_FIELDS}, c.id AS completion_id,
                   s.last_seen_at, s.ended_at, s.last_tool_json,
                   o.thread_id AS organized, o.repository_id, repo.name AS repository_name,
                   repo.root AS repository_root, o.project_id, p.name AS project_name,
                   EXISTS (SELECT 1 FROM messages m WHERE m.recipient_session_id = t.thread_id
                           AND m.wake_turn_id = t.turn_id) AS automatic_turn,
                   (SELECT cp.phase FROM thread_checkpoints cp WHERE cp.thread_id = t.thread_id
                    AND cp.phase != 'finished' ORDER BY cp.id DESC LIMIT 1) AS prior_phase
            FROM work_threads t JOIN sessions s ON s.session_id = t.thread_id
            {EXECUTION_JOINS}
            LEFT JOIN thread_organization o ON o.thread_id = t.thread_id
            LEFT JOIN work_repositories repo ON repo.id = o.repository_id
            LEFT JOIN named_projects p ON p.id = o.project_id
            WHERE {self._where}""", self.params).fetchall()
        store = self.threads.store
        self.executions = project_executions(store, rows)
        self.associations, self._session_rows, self.completions = {}, {}, {}
        self.automatic_turns, self.prior = set(), {}
        for row in rows:
            identity = row["session_id"]
            self._session_rows[identity] = {key: row[key] for key in (
                "last_seen_at", "ended_at", "turn_active", "last_tool_json")}
            if row["organized"] is not None:
                self.associations[identity] = {key: row[key] for key in (
                    "repository_id", "repository_name", "repository_root", "project_id", "project_name")}
            if row["completion_id"] is not None:
                self.completions[identity] = {"thread_id": identity, "id": row["completion_id"],
                                              "status": row["completion_status"], "completed_at": row["completed_at"]}
            if row["automatic_turn"]:
                self.automatic_turns.add(identity)
            if row["prior_phase"] is not None:
                self.prior[identity] = row["prior_phase"]

    def completion(self, thread_id):
        row = self.completions.get(thread_id)
        return {key: row[key] for key in ("id", "status", "completed_at")} if row else None

    def classification(self, thread):
        if not thread["turn_completion"]:
            return None
        row = self.classifications.get(AttentionStore._key(thread))
        if row is None:
            return None
        result = {key: row[key] for key in ("completion_id", "checkpoint_id", "model", "policy_version",
                  "status", "choice", "confidence", "attempts", "error", "updated_at")}
        result["probabilities"] = json.loads(row["probabilities_json"]) if row["probabilities_json"] else None
        return result

    def load_runtime(self, db):
        """Load the app-only fields without starting or resuming providers."""
        self.notification_owners = available_owners(db, self.threads.store)
        from .store import _json_object
        store = self.threads.store
        now = store.clock()
        self.sessions = {
            identity: {"presence": store._session_presence(row, now),
                       "turn_active": bool(row["turn_active"]),
                       "last_tool": _json_object(row["last_tool_json"])}
            for identity, row in self._session_rows.items()
        }
        self.browser = set(json.loads(db.execute(
            "SELECT json_group_array(thread_id) FROM browser_sessions WHERE thread_id IN (" + self.selected + ")",
            self.params).fetchone()[0]))
        self.dispatchers = {row[0] for row in db.execute(
            "SELECT thread_id FROM dispatch_settings WHERE enabled != 0 AND thread_id IN (" + self.selected + ")", self.params)}
        self.delegated = set() if self._explicit_ids else {row[0] for row in db.execute("""SELECT d.child_session_id FROM delegations d
            JOIN work_threads p ON p.thread_id = d.parent_session_id WHERE d.child_session_id IS NOT NULL""")}
        # Titles are read only for the sources of listed forks.
        self.titles = {row[0]: row[1] for row in db.execute("""SELECT thread_id, title FROM work_threads
            WHERE thread_id IN (SELECT forked_from_thread_id FROM work_threads
            WHERE thread_id IN (""" + self.selected + "))", self.params)}
        from .asks import AskStore
        self.blocking_asks = AskStore.open_blocking(
            db, [row["thread_id"] for row in self.rows] if self._explicit_ids else None
        )
        self.forks = defaultdict(list)
        for row in db.execute("""SELECT thread_id, title, created_at, forked_from_turn_id, forked_from_thread_id
            FROM work_threads WHERE forked_from_thread_id IN (""" + self.selected +
            ") ORDER BY created_at, thread_id", self.params):
            fork = dict(row)
            self.forks[fork.pop("forked_from_thread_id")].append(fork)

    def read(self, db, row):
        return self.threads._read(db, row, inventory=self)


_LISTED = """SELECT json_group_array(json_array(t.thread_id, s.cwd,
        COALESCE(NULLIF(t.project_cwd, ''), s.cwd),
        CASE WHEN t.attention = 'later' AND t.snoozed_until <= ? THEN 'now' ELSE t.attention END,
        o.thread_id IS NOT NULL,
        o.repository_id, o.project_id, t.thread_id IN (SELECT d.child_session_id FROM delegations d
            JOIN work_threads parent ON parent.thread_id = d.parent_session_id
            WHERE d.child_session_id IS NOT NULL), t.workspace_project_id))
    FROM work_threads t JOIN work_projects p ON p.id = t.project_id
    JOIN sessions s ON s.session_id = t.thread_id
    LEFT JOIN thread_organization o ON o.thread_id = t.thread_id"""


def listed_threads(threads, db, workspace=None):
    """Identify the threads an overview lists, without projecting their state.

    This is the ThreadInventory and BrowserSessions.list_work_threads boundary
    in one query: both placements, minus delegated workers of listed parents,
    within the UI workspace. Placement reflects due snoozes, and incomplete
    legacy records receive the same read-only organization projection.
    """
    from .workspaces import matches_workspace
    rows = json.loads(db.execute(_LISTED, (threads.store.clock(),)).fetchone()[0])
    if not all(row[4] for row in rows):
        creators = app_agent_creators(db)
        for row in rows:
            if not row[4]:
                association = OrganizationStore.projected_association(db, row[0], row[1], creators=creators)
                row[5], row[6] = association["repository_id"], association["project_id"]
    matches = {}
    listed = []
    for thread_id, cwd, project_cwd, attention, _, repository_id, project_id, delegated, workspace_project_id in rows:
        if delegated:
            continue
        if cwd not in matches:
            matches[cwd] = matches_workspace(cwd, workspace)
        if matches[cwd]:
            listed.append({"thread_id": thread_id, "attention": attention, "project_cwd": project_cwd,
                           "repository_id": repository_id, "project_id": project_id, "workspace_project_id": workspace_project_id})
    return listed


def external_kimi_threads(store, allows_workspace, *, archived=None, native_id=None):
    from .kimi_history import external_sessions
    with store.reading(), store._connection() as db:
        mapped = set()
        if has_table(db, "kimi_sessions"):
            mapped.update(row[0] for row in db.execute("""SELECT native_id FROM kimi_sessions k WHERE
                k.thread_id != 'kimi-native-' || k.native_id OR EXISTS (SELECT 1 FROM browser_sessions b WHERE b.thread_id=k.thread_id)"""))
    return external_sessions(mapped, archived=archived, native_id=native_id, allows_workspace=allows_workspace)
