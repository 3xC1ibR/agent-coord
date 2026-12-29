"""Stoic execution adapter hosted by the Ribbon Field runtime.

The remote run ledger owns scheduling. This adapter owns only durable delivery
receipts and delegates all provider execution to ExternalWorkRuntime.
"""
from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import re
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

from . import instruction_bindings
from .store import CoordinationError
from .codex_app_server import BrowserBusyError
from .external_work import FALLBACK, UNAVAILABLE
from .provider_limits import ProviderLimits

DEFAULT_ORIGIN = "https://tryblume.ai"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
TERMINAL_STATES = {"succeeded", "failed", "cancelled", "uncertain"}
COVERAGE_INTERVAL_SECONDS = 24 * 60 * 60
COVERAGE_RETRY_SECONDS = 10 * 60
# Stoic task reminders routed to these roles are confirmed with Stoic immediately
# before delivery, so a reminder already handled does not consume a holder turn.
PREFLIGHT_SOURCES = frozenset({"task"})
PREFLIGHT_ROLES = frozenset({"adjutant"})
PREFLIGHT_TIMEOUT_SECONDS = 5
PREFLIGHT_DISPOSITIONS = frozenset({"deliver", "covered", "superseded"})
COVERAGE_GUIDANCE = ("Stoic definitions route their runs to this Ribbon Field role, but no open conversation can "
                     "receive them. Until a holder is appointed, each run opens a new conversation with the "
                     "definition's own settings. Tell the user; choosing the holder is their decision "
                     "(agent-coord role transfer, or the role control in Ribbon Field). This notice is sent once "
                     "for this gap. No reply is required.")
TASK_COVERAGE_GUIDANCE = ("A Stoic task reminder could not reach its Ribbon Field role. The failed execution "
                          "records the delivery reason. Task reminders require a role holder. No reply is required.")


class StoicRequestError(CoordinationError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class StoicClient:
    """Bounded authenticated requests; credentials never enter saved receipts."""
    def __init__(self, base_url, token_file, timeout=10):
        self.base_url = base_url
        self.token_file = token_file
        self.timeout = timeout
        self.opener = build_opener(_NoRedirect())

    def request(self, method, path, body=None):
        try:
            token = Path(self.token_file).expanduser().read_text().strip()
        except OSError:
            raise StoicRequestError("Stoic credential file is unavailable.") from None
        if not token or len(token) > 16384 or "\n" in token or "\r" in token:
            raise StoicRequestError("Stoic credential file is invalid.")
        request = Request(self.base_url + path,
                          data=None if body is None else json.dumps(body, allow_nan=False).encode(),
                          method=method, headers={"Authorization": "Bearer " + token,
                                                  "Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError as exc:
            status = exc.code
            exc.close()
            raise StoicRequestError(f"Stoic returned HTTP {status}.", status) from None
        except (OSError, URLError):
            raise StoicRequestError("Stoic is unreachable; delivery will be retried.") from None
        if len(data) > MAX_RESPONSE_BYTES:
            raise StoicRequestError("Stoic response exceeds the supported size.")
        try:
            result = json.loads(data)
        except (ValueError, UnicodeError):
            raise StoicRequestError("Stoic returned invalid JSON.") from None
        if not isinstance(result, dict):
            raise StoicRequestError("Stoic returned an invalid response object.")
        return result


# Shorter than the 15 seconds that the command-line client waits for a reply.
CONFIGURE_WAIT_SECONDS = 10
INSTRUCTION_KEYS = {"job": "job_instructions", "review": "review_instructions"}


def _job_instructions(current, changes):
    """Merge local snapshots by job ID. Never interpret paths supplied by a run."""
    if not isinstance(changes, dict):
        raise CoordinationError("Stoic instructions must be a mapping by definition ID.")
    result = dict(current)
    for job_id, entry in changes.items():
        if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}", job_id):
            raise CoordinationError("Invalid Stoic job ID.")
        if entry is None:
            result.pop(job_id, None)
            continue
        if (not isinstance(entry, dict) or set(entry) != {"prompt_sha256", "text"}
                or not isinstance(entry["prompt_sha256"], str)
                or not re.fullmatch("[a-f0-9]{64}", entry["prompt_sha256"])):
            raise CoordinationError("Supply prompt_sha256 and text for each Stoic job.")
        if not instruction_bindings.normalize_text(entry["text"], verbatim=True):
            raise CoordinationError("Stoic job instructions cannot be empty.")
        result[job_id] = entry
    if len(result) > 128:
        raise CoordinationError("At most 128 Stoic jobs can have system instructions.")
    return result


def _instruction_summary(entry):
    if entry is None:
        return None
    return {"prompt_sha256": entry["prompt_sha256"],
            "system_sha256": instruction_bindings.content_digest(entry["text"]),
            "bytes": len(entry["text"].encode("utf-8"))}


def _job_entry(config, run):
    key = INSTRUCTION_KEYS.get(run.get("source")) if isinstance(run.get("source"), str) else None
    if key and isinstance(run.get("source_id"), str):
        return config.get(key, {}).get(run["source_id"])
    return None


class StoicIntegration:
    def __init__(self, external_work, *, client_factory=StoicClient):
        self.external_work = external_work
        self.sessions = external_work.sessions
        self.store = self.sessions.store
        self.client_factory = client_factory
        self.provider_limits = ProviderLimits(self.sessions)
        self.stopped = threading.Event()
        self.worker = None
        self.processing = threading.Lock()
        self.next_scan = 0.0
        self.scan_offset = 0
        self.last_error = None
        self.last_connected_at = None
        # Routing coverage is checked when the adapter starts, then once a day.
        self.next_coverage_check = 0.0
        self.coverage_checked_at = None
        # Content-free preflight counts since this runtime started.
        self.preflights = {"deliver": 0, "covered": 0, "superseded": 0, "unanswered": 0, "last_error": None}
        with self.store._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS stoic_route_gaps (
                    gap TEXT PRIMARY KEY, role TEXT NOT NULL, reason TEXT NOT NULL,
                    definitions_json TEXT NOT NULL, first_seen_at REAL NOT NULL, notified_at REAL
                );
                CREATE TABLE IF NOT EXISTS stoic_connection (
                    id INTEGER PRIMARY KEY CHECK(id=1), connection_id TEXT NOT NULL,
                    runner_id TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
                    base_url TEXT NOT NULL, token_file TEXT NOT NULL, cursor TEXT,
                    updated_at REAL NOT NULL, max_concurrent_runs INTEGER NOT NULL DEFAULT 2
                );
                CREATE TABLE IF NOT EXISTS stoic_execution_bindings (
                    run_id TEXT PRIMARY KEY, claim_id TEXT NOT NULL,
                    claim_token TEXT, run_json TEXT, state TEXT NOT NULL,
                    receipt_json TEXT, error TEXT, updated_at REAL NOT NULL
                );
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(stoic_connection)")}
            if "max_concurrent_runs" not in columns:
                db.execute("ALTER TABLE stoic_connection ADD COLUMN max_concurrent_runs INTEGER NOT NULL DEFAULT 2")
            if "policy_json" not in columns:
                db.execute("ALTER TABLE stoic_connection ADD COLUMN policy_json TEXT NOT NULL DEFAULT '{}'")
            db.execute("""INSERT OR IGNORE INTO stoic_connection
                (id,connection_id,runner_id,enabled,base_url,token_file,updated_at)
                VALUES (1,?,?,0,?,?,?)""", (uuid.uuid4().hex, "ribbon-field-" + uuid.uuid4().hex,
                DEFAULT_ORIGIN, str(Path("~/.config/stoic/codex-token").expanduser()), self.store.clock()))

    def _configuration(self):
        with self.store.reading(), self.store._connection() as db:
            config = dict(db.execute("SELECT * FROM stoic_connection WHERE id=1").fetchone())
        config.update(json.loads(config.pop("policy_json")))
        return config

    def status(self):
        config = self._configuration()
        with self.store.reading(), self.store._connection() as db:
            counts = {row[0]: row[1] for row in db.execute(
                "SELECT state,COUNT(*) FROM stoic_execution_bindings GROUP BY state")}
            denied = [dict(row) for row in db.execute(
                "SELECT run_id,error AS reason FROM stoic_execution_bindings WHERE state='denied' ORDER BY updated_at DESC LIMIT 20")]
            recipient = self._notice_recipient(db, config)
        return {"enabled": bool(config["enabled"]), "base_url": config["base_url"],
                "token_file": config["token_file"], "runner_id": config["runner_id"],
                "max_concurrent_runs": config["max_concurrent_runs"],
                "allowed_roots": config.get("allowed_roots", []),
                "allowed_permission_modes": config.get("allowed_permission_modes", {}),
                "allowed_models": config.get("allowed_models", {}),
                **{field: {key: _instruction_summary(entry) for key, entry in config.get(field, {}).items()}
                   for field in INSTRUCTION_KEYS.values()},
                "credential_configured": Path(config["token_file"]).is_file(),
                "last_connected_at": self.last_connected_at, "last_error": self.last_error,
                "runs": counts, "denied_runs": denied,
                "notice_session_id": recipient,
                "route_coverage_checked_at": self.coverage_checked_at, "uncovered_roles": self._gaps(),
                "preflights": dict(self.preflights)}

    def configure(self, body):
        policy_keys = {"allowed_roots", "allowed_permission_modes", "allowed_models", *INSTRUCTION_KEYS.values()}
        if not isinstance(body, dict) or set(body) - {"enabled", "base_url", "token_file", "max_concurrent_runs",
                                                      "notice_session_id"} - policy_keys:
            raise CoordinationError("Unknown Stoic connection setting.")
        if "enabled" in body and not isinstance(body["enabled"], bool):
            raise CoordinationError("Stoic enabled must be a boolean.")
        if "max_concurrent_runs" in body and (type(body["max_concurrent_runs"]) is not int
                or not 1 <= body["max_concurrent_runs"] <= 16):
            raise CoordinationError("Stoic max_concurrent_runs must be an integer from 1 to 16.")
        policy_changes = {}
        if "allowed_roots" in body:
            roots = body["allowed_roots"]
            if (not isinstance(roots, list) or len(roots) > 32 or any(
                    not isinstance(root, str) or not root or len(root) > 4096
                    or not Path(root).expanduser().is_absolute() for root in roots)):
                raise CoordinationError("Stoic allowed_roots must be a list of absolute directory paths.")
            policy_changes["allowed_roots"] = list(dict.fromkeys(str(Path(root).expanduser().resolve()) for root in roots))
        for key in ("allowed_permission_modes", "allowed_models"):
            if key not in body:
                continue
            value = body[key]
            if (not isinstance(value, dict) or len(value) > 16 or any(
                    not isinstance(client, str) or not client or len(client) > 200
                    or not isinstance(entries, list) or len(entries) > 100
                    or any(not isinstance(entry, str) or not entry.strip() or len(entry) > 200 for entry in entries)
                    for client, entries in value.items())):
                raise CoordinationError(f"Stoic {key} must map provider names to lists of exact identifiers.")
            policy_changes[key] = value
        if "notice_session_id" in body:
            recipient = body["notice_session_id"]
            if recipient is not None:
                if not isinstance(recipient, str) or not recipient or len(recipient) > 200:
                    raise CoordinationError("Stoic notice_session_id must be a conversation ID or null.")
                with self.store.reading(), self.store._connection() as db:
                    if not db.execute("SELECT 1 FROM sessions WHERE session_id=?", (recipient,)).fetchone():
                        raise CoordinationError("Stoic notice_session_id does not name a known conversation.")
            policy_changes["notice_session_id"] = recipient
        # Configuration never changes underneath an in-flight authenticated request.
        # One pass usually ends within seconds, so wait for it before refusing.
        if not self.processing.acquire(timeout=CONFIGURE_WAIT_SECONDS):
            raise BrowserBusyError("Stoic is synchronizing. Retry the connection change shortly.")
        try:
            config = self._configuration()
            origin = body.get("base_url", config["base_url"])
            if not isinstance(origin, str):
                raise CoordinationError("Stoic base_url must be an HTTPS origin.")
            parsed = urlsplit(origin)
            local_http = parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
            if (not parsed.hostname or (parsed.scheme != "https" and not local_http)
                    or parsed.username or parsed.password or parsed.query or parsed.fragment
                    or parsed.path not in {"", "/"}):
                raise CoordinationError("Stoic base_url must be an HTTPS origin (HTTP is allowed for localhost).")
            origin = origin.rstrip("/")
            token_file = body.get("token_file", config["token_file"])
            if not isinstance(token_file, str) or not token_file.strip() or len(token_file) > 4096:
                raise CoordinationError("Specify a Stoic credential file path.")
            token_file = str(Path(token_file).expanduser().resolve())
            changed_identity = origin != config["base_url"] or token_file != config["token_file"]
            policy = {key: config[key] for key in policy_keys | {"notice_session_id"} if key in config}
            policy.update(policy_changes)
            for field in INSTRUCTION_KEYS.values():
                if changed_identity:
                    policy.pop(field, None)
                if field in body:
                    policy[field] = _job_instructions(policy.get(field, {}), body[field])
            if sum(len(policy.get(field, {})) for field in INSTRUCTION_KEYS.values()) > 128:
                raise CoordinationError("At most 128 Stoic definitions can have system instructions.")
            encoded_policy = json.dumps(policy)
            with self.store._connection() as db:
                active = db.execute("SELECT 1 FROM stoic_execution_bindings WHERE state NOT IN ('published','denied') LIMIT 1").fetchone()
                if changed_identity and active:
                    raise CoordinationError("Finish or reconcile existing Stoic runs before changing the connection.")
                if changed_identity:
                    db.execute("DELETE FROM stoic_execution_bindings")
                    db.execute("UPDATE stoic_connection SET connection_id=?,cursor=NULL WHERE id=1", (uuid.uuid4().hex,))
                db.execute("UPDATE stoic_connection SET enabled=?,base_url=?,token_file=?,updated_at=? WHERE id=1",
                           (int(body.get("enabled", bool(config["enabled"]))), origin, token_file, self.store.clock()))
                if "max_concurrent_runs" in body:
                    db.execute("UPDATE stoic_connection SET max_concurrent_runs=? WHERE id=1", (body["max_concurrent_runs"],))
                db.execute("UPDATE stoic_connection SET policy_json=? WHERE id=1", (encoded_policy,))
            self.next_scan = 0
            self.scan_offset = 0
            self.last_error = None
            self.next_coverage_check = 0.0
        finally:
            self.processing.release()
        return self.status()

    def _gaps(self):
        with self.store.reading(), self.store._connection() as db:
            return [{"role": row["role"], "reason": row["reason"], "definitions": json.loads(row["definitions_json"]),
                     "first_seen_at": row["first_seen_at"], "notified_at": row["notified_at"]}
                    for row in db.execute("SELECT * FROM stoic_route_gaps ORDER BY first_seen_at, gap")]

    def _authorize_holder(self, record):
        """A routed run may enter only a conversation that local policy would let Stoic start."""
        config = self._configuration()
        modes = {record.get("permission_mode"), record.get("permission_mode_effective") or record.get("permission_mode")}
        try:
            for mode in modes:
                self._authorize_settings(config, {"cwd": record.get("cwd"), "client": record.get("client"),
                                                  "permission_mode": mode, "model": record.get("model")})
        except CoordinationError as exc:
            raise CoordinationError("The role holder is outside the local Stoic execution policy. " + str(exc)) from None

    @staticmethod
    def _routed(binding):
        text = binding.get("run_json") or ""
        return '"route"' in text and json.loads(text).get("route") is not None

    @staticmethod
    def _within_roots(config, directory):
        if not isinstance(directory, str) or not Path(directory).expanduser().is_absolute():
            return False
        resolved = Path(directory).expanduser().resolve()
        return any(resolved.is_relative_to(Path(root)) for root in config.get("allowed_roots", []))

    def _awaiting_holder(self, config, binding):
        """A routed run that waits for its holder has started no provider work."""
        if not self._routed(binding):
            return False
        local = self.external_work.get("stoic:" + config["connection_id"], binding["run_id"])
        return bool(local and local["state"] == "pending"
                    and (local.get("delivery") or {}).get("outcome") == "waiting")

    @staticmethod
    def _gap_key(status):
        return "role:" + status["role_id"] if status.get("role_id") else "name:" + str(status.get("role")).casefold()

    def _record_gaps(self, gaps, *, complete):
        """Save uncovered roles; a complete check also clears the gaps that have closed."""
        now = self.store.clock()
        with self.store.database_operation("stoic.route_gaps", priority="background"), self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            if complete:
                known = [row[0] for row in db.execute("SELECT gap FROM stoic_route_gaps")]
                db.executemany("DELETE FROM stoic_route_gaps WHERE gap=?", [(gap,) for gap in known if gap not in gaps])
            for gap, value in gaps.items():
                db.execute("""INSERT INTO stoic_route_gaps (gap,role,reason,definitions_json,first_seen_at)
                    VALUES (?,?,?,?,?) ON CONFLICT(gap) DO UPDATE SET role=excluded.role,reason=excluded.reason,
                    definitions_json=excluded.definitions_json""",
                    (gap, value["role"], value["reason"], json.dumps(value["definitions"][:20]), now))

    @staticmethod
    def _notice_recipient(db, config):
        """Treat a configured role holder's conversation as a durable role address."""
        from .supervision import _exists
        anchor = config.get("notice_session_id")
        if not anchor or not _exists(db, "workspace_role_appointments"):
            return anchor
        roles = db.execute("""SELECT r.holder_session_id FROM workspace_roles r WHERE r.role_id IN (
            SELECT role_id FROM workspace_role_appointments WHERE to_session_id=? OR from_session_id=?)
            LIMIT 2""", (anchor, anchor)).fetchall()
        if not roles:
            return anchor
        if len(roles) == 1:
            return roles[0]["holder_session_id"]
        # A conversation that held several roles is an ambiguous address.
        return None

    def _notify_gaps(self, config):
        """Send one notice for each uncovered role that has not been announced."""
        from .supervision import retired
        if not config.get("notice_session_id"):
            return
        with self.store.database_operation("stoic.route_notice", priority="background"), self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            recipient = self._notice_recipient(db, config)
            if (not recipient or not db.execute("SELECT 1 FROM sessions WHERE session_id=?", (recipient,)).fetchone()
                    or retired(db, recipient)):
                return
            now = self.store.clock()
            for row in db.execute("SELECT * FROM stoic_route_gaps WHERE notified_at IS NULL ORDER BY first_seen_at, gap").fetchall():
                definitions = json.loads(row["definitions_json"])
                guidance = TASK_COVERAGE_GUIDANCE if all(item["source"] == "task" for item in definitions) else COVERAGE_GUIDANCE
                body = json.dumps({"event": "stoic_role_uncovered", "role": row["role"], "reason": row["reason"],
                                   "definitions": definitions, "guidance": guidance}, ensure_ascii=True)
                # The integration is not a session, so the notice is addressed from the recipient to itself.
                self.store._insert_message(db, sender_session_id=recipient, recipient_session_id=recipient, body=body,
                                           classification="action_required",
                                           thread_id="stoic-role-coverage:" + row["gap"] + ":" + uuid.uuid4().hex[:12],
                                           reply_required=False, now=now)
                db.execute("UPDATE stoic_route_gaps SET notified_at=? WHERE gap=?", (now, row["gap"]))

    def _inspect(self, route, directory):
        try:
            return self.external_work.inspect_route(route, directory, holder_policy=self._authorize_holder)
        except CoordinationError as exc:
            return {"deliverable": False, "reason": str(exc)[:500], "role_id": None,
                    "role": route.get("role") if isinstance(route, dict) else None, "thread_id": None}

    def _observe_route_gap(self, config, run, delivery):
        """Record an uncovered role as soon as an assignment cannot reach it."""
        if delivery["outcome"] not in {FALLBACK, UNAVAILABLE}:
            return
        directory = (run["settings"] or {}).get("cwd") if delivery["outcome"] == FALLBACK else None
        status = self._inspect(run["route"], directory)
        if status["deliverable"]:
            return
        gap = self._gap_key(status)
        with self.store.reading(), self.store._connection() as db:
            if db.execute("SELECT 1 FROM stoic_route_gaps WHERE gap=?", (gap,)).fetchone():
                return
        self._record_gaps({gap: {"role": str(status["role"]), "reason": status["reason"], "definitions": [{
            "source": run.get("source"), "id": run.get("source_id"), "name": run.get("name"),
            "cwd": directory}]}}, complete=False)
        self._notify_gaps(config)

    def check_coverage(self, client, config):
        """Compare every routed Stoic definition with the roles that can receive its runs."""
        definitions, offset = [], 0
        while offset < 2000:
            page = client.request("GET", "/api/execution/definitions?" + urlencode(
                {"routed": "true", "limit": 100, "offset": offset}))
            rows = page.get("definitions")
            if not isinstance(rows, list):
                raise StoicRequestError("Stoic returned an invalid definition list.")
            definitions.extend(row for row in rows if isinstance(row, dict) and isinstance(row.get("route"), dict)
                               and row["route"])
            if len(rows) < 100:
                break
            offset += 100
        gaps = {}
        for definition in definitions:
            if not self._within_roots(config, definition.get("cwd")):
                # Local policy would deny this definition's runs; another runner serves it.
                continue
            status = self._inspect(definition["route"], definition.get("cwd"))
            if status["deliverable"]:
                continue
            gap = gaps.setdefault(self._gap_key(status), {"role": str(status["role"]), "reason": status["reason"],
                                                          "definitions": []})
            gap["definitions"].append({key: definition.get(key) for key in ("source", "id", "name", "cwd")})
        self._record_gaps(gaps, complete=True)
        self._notify_gaps(config)
        self.coverage_checked_at = self.store.clock()

    def _bindings(self):
        with self.store.reading(), self.store._connection() as db:
            rows = []
            # Give recovery and new work their own bounded pages so neither a
            # large pending queue nor historical uncertainty can starve them.
            for predicate in ("state NOT IN ('published','conflict','claiming','denied','uncertain')",
                              "state IN ('claiming','denied')", "state='uncertain'"):
                rows.extend(dict(row) for row in db.execute(
                    "SELECT * FROM stoic_execution_bindings WHERE " + predicate + " ORDER BY updated_at LIMIT 100"))
            return rows

    def _save(self, run_id, **values):
        allowed = {"claim_token", "run_json", "state", "receipt_json", "error"}
        if set(values) - allowed:
            raise ValueError("Invalid binding field")
        values["updated_at"] = self.store.clock()
        with self.store.database_operation("stoic.binding", priority="background"), self.store._connection() as db:
            db.execute("UPDATE stoic_execution_bindings SET " + ",".join(key + "=?" for key in values)
                       + " WHERE run_id=?", (*values.values(), run_id))

    def _stage(self, run_id):
        if not isinstance(run_id, str) or not run_id or len(run_id) > 200:
            raise StoicRequestError("Stoic returned an invalid run identifier.")
        with self.store.database_operation("stoic.stage", priority="background"), self.store._connection() as db:
            db.execute("""INSERT OR IGNORE INTO stoic_execution_bindings
                (run_id,claim_id,state,updated_at) VALUES (?,?,'claiming',?)""",
                (run_id, uuid.uuid4().hex, self.store.clock()))

    def _run_path(self, run_id):
        return "/api/execution/runs/" + quote(run_id, safe="")

    @staticmethod
    def _holder_only(run):
        route = run.get("route")
        return run.get("source") == "task" and isinstance(route, dict) and set(route) == {"role"} and isinstance(route["role"], str)

    def _authorize_settings(self, config, settings):
        cwd = settings.get("cwd")
        if not isinstance(cwd, str) or not Path(cwd).expanduser().is_absolute():
            raise CoordinationError("Stoic execution requires an absolute working directory.")
        resolved = Path(cwd).expanduser().resolve()
        if not any(resolved.is_relative_to(Path(root)) for root in config.get("allowed_roots", [])):
            raise CoordinationError("The working directory is outside the local Stoic execution policy.")
        client = settings.get("client")
        if settings.get("permission_mode") not in config.get("allowed_permission_modes", {}).get(client, []):
            raise CoordinationError("The provider or permission mode is not allowed by the local Stoic execution policy.")
        models = config.get("allowed_models", {})
        if client in models and settings.get("model") not in models[client]:
            raise CoordinationError("The model is not allowed by the local Stoic execution policy.")

    @staticmethod
    def _prompt(run):
        if "scheduled_at" not in run:
            return run["prompt"]
        context = {"run_id": run["id"], **{key: run.get(key) for key in ("source", "source_id", "occurrence_id", "scheduled_at")}}
        return ("Stoic execution context (immutable occurrence):\n" + json.dumps(context, sort_keys=True)
                + "\n\nInstructions:\n" + run["prompt"])

    @staticmethod
    def _conversation_name(run):
        name = run.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        scheduled_at = run.get("scheduled_at")
        if run.get("source") != "job" or not run.get("occurrence_id") or not isinstance(scheduled_at, str):
            return name
        try:
            if scheduled_at.endswith("Z"):
                scheduled_at = scheduled_at[:-1] + "+00:00"
            scheduled = datetime.fromisoformat(scheduled_at)
            if scheduled.tzinfo is None:
                return name
            local = scheduled.astimezone()
        except (ValueError, OverflowError, OSError):
            return name
        suffix = f" · {local:%a %b} {local.day}, {local.year}"
        return name[:160 - len(suffix)].rstrip() + suffix

    def _preflight(self, run_id, inputs):
        """Ask Stoic whether a routed task reminder still needs its holder.

        Read-only on both sides and advisory: only an explicit covered or
        superseded answer for this run's own occurrence settles the run; any
        other answer, an error or a missing endpoint delivers it as usual.
        """
        route = inputs.get("route") if isinstance(inputs, dict) else None
        if not isinstance(route, dict) or str(route.get("role")).casefold() not in PREFLIGHT_ROLES:
            return None
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT claim_token, run_json FROM stoic_execution_bindings WHERE run_id=?",
                             (run_id,)).fetchone()
        if row is None or not row["claim_token"] or not row["run_json"]:
            return None
        run = json.loads(row["run_json"])
        occurrence = run.get("occurrence_id")
        if run.get("source") not in PREFLIGHT_SOURCES or not isinstance(occurrence, str) or not occurrence:
            return None
        config = self._configuration()
        try:
            client = self.client_factory(config["base_url"], config["token_file"], PREFLIGHT_TIMEOUT_SECONDS)
            answer = client.request("POST", self._run_path(run_id) + "/preflight",
                                    {"runner_id": config["runner_id"], "claim_token": row["claim_token"]})
        except Exception as exc:
            self.preflights["unanswered"] += 1
            self.preflights["last_error"] = (str(exc) if isinstance(exc, StoicRequestError)
                                             else "Stoic preflight failed.")[:200]
            return None
        disposition, reason = answer.get("disposition"), answer.get("reason")
        if (disposition not in PREFLIGHT_DISPOSITIONS or answer.get("occurrence_id") != occurrence
                or not isinstance(reason, str) or not reason.strip() or len(reason) > 1000):
            self.preflights["unanswered"] += 1
            self.preflights["last_error"] = "Stoic returned an unusable preflight answer."
            return None
        self.preflights[disposition] += 1
        return None if disposition == "deliver" else (disposition, reason.strip())

    def _available_client(self, config, candidates):
        """Resolve only server-offered, locally permitted settings. No trial turns."""
        for settings in candidates:
            try:
                self._authorize_settings(config, settings)
                client, model = settings["client"], settings["model"]
                snapshot = self.provider_limits.refresh(client)
                account = next(row for row in snapshot["providers"] if row["provider"] == client)
                if account["state"] != "ready" or account["stale"]:
                    continue
                windows = {row["id"]: row["used_percent"] for row in account["windows"]}
                if client == "antigravity":
                    if not model.startswith(("claude-", "gpt-")):
                        continue
                    usage = [windows.get(key) for key in ("3p-weekly", "3p-5h")]
                else:
                    usage = list(windows.values())
                if not usage or not all(type(n) in (int, float) and 0 <= n < 100 for n in usage):
                    continue
                if any(model in (entry.get("id"), entry.get("model")) for entry in self.sessions.models(client)):
                    return client
            except Exception:
                # An unavailable catalogue or quota service cannot veto publication
                # of the original failure. Never include provider exceptions in a receipt.
                continue
        return None

    def _synchronize(self, client, config, binding):
        run_id = binding["run_id"]
        path = self._run_path(run_id)
        source = "stoic:" + config["connection_id"]
        if binding["state"] in {"claiming", "denied"}:
            offered = client.request("GET", path)
            if offered.get("status") in {"completed", "failed", "cancelled"}:
                binding["state"] = "published"
                self._save(run_id, state="published", error=None)
                return
            if not self._holder_only(offered) and not isinstance(offered.get("settings"), dict):
                raise StoicRequestError("Stoic returned an invalid execution offer.")
            try:
                # Recover an already accepted claim even if local policy has
                # since narrowed; the pre-submit check can then report a
                # definite not-started failure under the recovered ownership.
                if not self._holder_only(offered) and offered.get("runner_id") != config["runner_id"]:
                    self._authorize_settings(config, offered["settings"])
            except CoordinationError as exc:
                # A local configuration error must not consume a source
                # occurrence that another appropriately configured runner can do.
                binding["state"] = "denied"
                self._save(run_id, state="denied", error=str(exc))
                raise StoicRequestError(str(exc)) from None
            if self.stopped.is_set():
                return
            claimed = client.request("POST", path + "/claim", {
                "runner_id": config["runner_id"], "claim_id": binding["claim_id"]})
            run, claim_token = claimed.get("run"), claimed.get("claim_token")
            if (not isinstance(run, dict) or run.get("id") != run_id
                    or not isinstance(run.get("prompt"), str) or not run["prompt"].strip()
                    or (not self._holder_only(run) and not isinstance(run.get("settings"), dict))
                    or not isinstance(claim_token, str) or not claim_token):
                raise StoicRequestError("Stoic returned an invalid claim receipt.")
            run["submission_prompt"] = self._prompt(run)
            # Pin the local choice across maintenance and restarts, ignoring remote fields.
            run["local_instructions"] = _instruction_summary(_job_entry(config, run))
            binding.update(claim_token=claim_token, run_json=json.dumps(run), state="claimed")
            self._save(run_id, claim_token=claim_token, run_json=binding["run_json"], state="claimed")
        auth = {"runner_id": config["runner_id"], "claim_token": binding["claim_token"]}
        routed = self._routed(binding)
        if routed:
            # A routed run that outlived a restart waits for this policy before it
            # is delivered; the preflight is registered first so none skips it.
            self.external_work.register_delivery_check(source, self._preflight)
            self.external_work.register_holder_policy(source, self._authorize_holder)
        if binding["receipt_json"]:
            receipt = json.loads(binding["receipt_json"])
            client.request("POST", path + "/result?view=receipt", receipt)
            self._save(run_id, state="uncertain" if receipt["status"] == "uncertain" else "published",
                       receipt_json=None if receipt["status"] == "uncertain" else binding["receipt_json"], error=None)
            return
        local = self.external_work.get(source, run_id)
        if binding["state"] == "uncertain" and (local is None or local["state"] == "uncertain"):
            self._save(run_id, state="uncertain")
            return
        # Renew/check ownership before any new provider submission. A rejected
        # heartbeat must never turn a previously owned run into a fresh launch.
        heartbeat = client.request("POST", path + "/heartbeat", {
            **auth, "thread_id": local.get("thread_id") if local else None,
            "turn_id": local.get("turn_id") if local else None})
        remote_status = heartbeat.get("status")
        if remote_status in {"completed", "failed"}:
            if local and local["state"] not in TERMINAL_STATES:
                self.external_work.cancel(source, run_id)
            self._save(run_id, state="published", error=None)
            return
        if remote_status == "cancelled":
            if local:
                self.external_work.cancel(source, run_id)
                local = self.external_work.get(source, run_id)
            else:
                local = {"state": "cancelled", "result": None, "error": "Cancelled before launch."}
        elif remote_status == "uncertain" and local is None:
            # The engine reserves its durable row before contacting a provider.
            # No row is positive evidence that this runtime never started it.
            local = {"state": "failed", "result": None,
                     "error": "Execution did not start before its lease expired."}
        elif remote_status not in {"running", "uncertain"}:
            raise StoicRequestError("Stoic returned an invalid execution state.")
        elif local is None:
            if self.stopped.is_set() or not config["enabled"]:
                return
            run = json.loads(binding["run_json"])
            try:
                settings = None if self._holder_only(run) else run["settings"]
                if settings is not None:
                    self._authorize_settings(config, settings)
                name = self._conversation_name(run)
                # A route is passed only when the run names one; other runs use the unchanged call.
                routing = ({"route": run["route"], "holder_policy": self._authorize_holder}
                           if run.get("route") is not None else {})
                # Stoic's notify="failures" means the user wants to hear only
                # about failures; RF expresses that as a quiet conversation.
                presentation = {"quiet": True} if run.get("notify") == "failures" else {}
                if run.get("start_before") is not None:
                    try:
                        deadline = datetime.fromisoformat(run["start_before"].replace("Z", "+00:00"))
                        if deadline.tzinfo is None:
                            raise ValueError
                        presentation["start_before"] = deadline.timestamp()
                    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
                        raise CoordinationError("Invalid Stoic launch deadline.") from None
                    if self.store.clock() >= presentation["start_before"]:
                        raise CoordinationError("The Stoic launch deadline passed.")
                entry = _job_entry(config, run)
                if run.get("local_instructions") != _instruction_summary(entry):
                    raise CoordinationError("Local Stoic job instructions changed after claim. Request a new run.")
                if entry:
                    if routing:
                        raise CoordinationError("Stoic job instructions require a new conversation without a route.")
                    if instruction_bindings.content_digest(run["prompt"]) != entry["prompt_sha256"]:
                        raise CoordinationError("Stoic job prompt differs from its local instruction registration.")
                    presentation["prepared_binding"] = instruction_bindings.prepare(
                        settings["client"], settings["cwd"], system_instructions=entry["text"], verbatim=True)
                local = self.external_work.submit(source, run_id, settings,
                                                  run.get("submission_prompt", self._prompt(run)), name=name,
                                                  request_text=run["prompt"] if name is None else None,
                                                  **routing, **presentation)
            except BrowserBusyError:
                # Maintenance refuses work before durable admission. Retain
                # ownership and retry after the runtime resumes.
                local = self.external_work.get(source, run_id)
                if local is None:
                    return
            except CoordinationError as exc:
                # A persisted submission may have reached the provider even if
                # its reply was lost. The engine is authoritative about that.
                local = self.external_work.get(source, run_id)
                if local is None:
                    local = {"state": "failed", "result": None, "error": str(exc)[:1000]}
            # A refusal may arrive synchronously inside submit(). Bind the
            # exact thread and turn on the next renewal before reporting it.
            if local.get("pre_work_stop"):
                self._save(run_id, state="submitted")
                return
        state = local["state"]
        delivery = local.get("delivery") if routed else None
        if delivery:
            self._observe_route_gap(config, json.loads(binding["run_json"]), delivery)
        if state in TERMINAL_STATES:
            status = "completed" if state == "succeeded" else state
            receipt = {**auth, "receipt_id": "result:" + binding["claim_id"] + ":" + status,
                       "status": status,
                       "result": local.get("result"), "error": local.get("error")}
            if (state == "failed" and local.get("pre_work_stop") and remote_status == "running"
                    and not routed and config["enabled"] and not self.stopped.is_set()):
                candidates = json.loads(binding["run_json"]).get("retry_candidates")
                if candidates and (alternate := self._available_client(config, candidates)):
                    receipt["pre_work_stop"] = {"category": local["pre_work_stop"], "retry_client": alternate}
            if delivery:
                # Stoic records how a routed run was delivered, including a fallback and its reason.
                receipt["delivery"] = {key: delivery[key][:1000] if key == "reason" else delivery[key]
                                       for key in ("route", "outcome", "thread_id", "reason")
                                       if delivery.get(key) is not None}
            # Save the exact terminal bytes before network publication. A lost
            # response reuses the receipt, including after process restart.
            self._save(run_id, receipt_json=json.dumps(receipt), state="reporting")
            client.request("POST", path + "/result?view=receipt", receipt)
            self._save(run_id, state="uncertain" if state == "uncertain" else "published",
                       receipt_json=None if state == "uncertain" else json.dumps(receipt), error=None)
        elif binding["state"] != "submitted":
            self._save(run_id, state="submitted", error=None)

    def process_once(self, *, wait=False):
        if self.stopped.is_set() or not self.processing.acquire(blocking=False):
            return
        try:
            config = self._configuration()
            bindings = self._bindings()
            if not config["enabled"] and not any(b["state"] not in {"claiming", "denied"} for b in bindings):
                return
            client = self.client_factory(config["base_url"], config["token_file"])
            failures = []
            active_count = sum(b["state"] not in {"claiming", "denied", "uncertain"}
                               and not self._awaiting_holder(config, b) for b in bindings)
            for binding in bindings:
                if self.stopped.is_set():
                    return
                was_claiming = binding["state"] in {"claiming", "denied"}
                if was_claiming:
                    admission = getattr(self.sessions, "admission", None)
                    if (not config["enabled"] or active_count >= config["max_concurrent_runs"]
                            or (admission is not None and admission.paused)):
                        continue
                try:
                    self._synchronize(client, config, binding)
                except Exception as exc:
                    error = str(exc) if isinstance(exc, StoicRequestError) else "Stoic run synchronization failed; inspect its execution."
                    try:
                        if isinstance(exc, StoicRequestError) and exc.status in {404, 409, 410, 412}:
                            local = self.external_work.get("stoic:" + config["connection_id"], binding["run_id"])
                            if local and local["state"] not in TERMINAL_STATES:
                                self.external_work.cancel("stoic:" + config["connection_id"], binding["run_id"])
                            self._save(binding["run_id"], state="conflict", error=error)
                        else:
                            self._save(binding["run_id"], error=error)
                    except Exception:
                        # One broken binding must not prevent other owners from
                        # renewing leases or publishing already completed work.
                        error = "Stoic run recovery failed; inspect its execution."
                    failures.append(error)
                finally:
                    if was_claiming and binding["state"] not in {"claiming", "denied"}:
                        active_count += 1
            if not config["enabled"]:
                self.last_error = failures[0] if failures else None
                return
            now = self.store.clock()
            if now >= self.next_scan:
                page = client.request("GET", "/api/execution/runs?" + urlencode({"status": "pending", "limit": 100,
                                      "view": "ids", "offset": self.scan_offset}))
                rows = page.get("runs")
                if not isinstance(rows, list):
                    raise StoicRequestError("Stoic returned an invalid pending-run list.")
                for run in rows:
                    self._stage(run.get("id") if isinstance(run, dict) else None)
                self.scan_offset = self.scan_offset + len(rows) if len(rows) == 100 else 0
                self.next_scan = now + 30
            # The durable pending-run scan is authoritative. Feed events only
            # reduce latency, and cursor expiry never discards pending work.
            query = {"after": config["cursor"] or "latest", "wait": 5 if wait else 0, "limit": 100,
                     "types": "execution.run.available"}
            try:
                feed = client.request("GET", "/api/event-feed?" + urlencode(query))
                cursor = feed.get("next_cursor")
                if not isinstance(cursor, str) or len(cursor) > 2000:
                    raise StoicRequestError("Stoic returned an invalid event cursor.")
                if feed.get("events") or feed.get("has_more"):
                    self.next_scan = 0
                with self.store.database_operation("stoic.cursor", priority="background"), self.store._connection() as db:
                    db.execute("UPDATE stoic_connection SET cursor=? WHERE id=1", (cursor,))
            except StoicRequestError as exc:
                if exc.status in {400, 404, 410, 422}:
                    self.next_scan = 0
                    with self.store._connection() as db:
                        db.execute("UPDATE stoic_connection SET cursor=NULL WHERE id=1")
                else:
                    raise
            self.last_error = failures[0] if failures else None
            self.last_connected_at = self.store.clock()
            if self.store.clock() >= self.next_coverage_check:
                try:
                    self.check_coverage(client, config)
                    self.next_coverage_check = self.store.clock() + COVERAGE_INTERVAL_SECONDS
                except Exception as exc:
                    # Coverage is advisory and never interrupts runs. A Stoic release
                    # without the definition list is checked again a day later.
                    unsupported = isinstance(exc, StoicRequestError) and exc.status in {400, 404, 405, 422}
                    self.next_coverage_check = self.store.clock() + (
                        COVERAGE_INTERVAL_SECONDS if unsupported else COVERAGE_RETRY_SECONDS)
        except StoicRequestError as exc:
            self.last_error = str(exc)
        finally:
            self.processing.release()

    def start(self):
        if self.worker is None:
            self.worker = threading.Thread(target=self._run, name="stoic-integration", daemon=True)
            self.worker.start()

    def _run(self):
        while not self.stopped.is_set():
            try:
                self.process_once(wait=True)
            except Exception:
                # Provider errors must not disclose credentials or response
                # contents, or silently kill synchronization for every job.
                self.last_error = "Stoic synchronization failed; inspect the run before retrying."
            self.stopped.wait(30 if self.last_error else 5)

    def close(self):
        self.stopped.set()
        if self.worker is not None:
            # Provider calls already admitted must finish before the owning
            # server closes BrowserSessions and its persistence workers.
            self.worker.join()


def start_connector(external_work):
    connector = StoicIntegration(external_work)
    connector.start()
    return connector
