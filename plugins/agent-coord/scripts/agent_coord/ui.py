from __future__ import annotations

import errno
import gzip
import hashlib
import ipaddress
import json
import os
import queue
import re
import secrets
import socket
import socketserver
import sqlite3
import sys
import threading
import time
import webbrowser
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import functools
from functools import lru_cache
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from .remote_access import PAIR_PAGE, RemoteAccess
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .codex_app_server import BrowserBusyError, BrowserSessions
from .submission_receipts import SubmissionUncertainError
from .asks import AskOwnerChangedError
from .ui_error_alerts import UiErrorAlertLedger, client_report as report_client_alert, list_alerts
from .image_inputs import MAX_MESSAGE_BODY_BYTES
from .managed_pty import read_delegation_output
from .navigation import NavigationStore
from .store import CoordinationError, CoordinationStore
from .thread_control import ThreadControlWorker
from .app_control import AppControlWorker
from .message_timeline import message_timeline, message_cursor, message_changes, message_sends
from .thread_preview import thread_preview
from .threads import change_origin
from .views import ViewStore
from .web_push import WebPush
from .native_push import NativePush
from .workspaces import (
    matches_workspace,
    require_thread_workspaces,
    resolve_workspace,
    thread_in_workspace,
)
from .organization import repository_root
from .workspace_files import FolderUnavailableError, workspace_files
from .skill_catalog import skill_catalog
from .session_defaults import session_defaults
from .speech import Speech, spoken_text
from .jev_settings import JevSettings
from . import notification_policy
from . import antigravity_compaction_settings
from .provider_limits import ProviderLimits
from .coordination_metrics import CoordinationMetrics
from . import external_work_control, launch_metrics

DEFAULT_UI_HOST = "127.0.0.1"
DEFAULT_UI_PORT = 8765
DEFAULT_OUTPUT_BYTES = 24 * 1024
SORT_KEYS = {"created", "last_activity", "name"}
_CLIENT_DISCONNECT_ERRNOS = {errno.ECONNABORTED, errno.ECONNRESET, errno.EPIPE}
_WEB_ROOT = Path(__file__).with_name("web")
_WORKSPACE_ASSET = re.compile(rb'(?:src|href)="/((?:dist/)?[a-zA-Z0-9_-]+\.(?:js|css))"')


@lru_cache(maxsize=192)
def _asset_digest(path, file_identity):
    return hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii")


def _workspace_document(web_root):
    def versioned(match):
        path = web_root / match[1].decode("ascii")
        stat = path.stat()
        digest = _asset_digest(path, (stat.st_ino, stat.st_ctime_ns, stat.st_size))
        return match[0][:-1] + b"?v=" + digest + b'"'

    document = _WORKSPACE_ASSET.sub(versioned, (web_root / "index.html").read_bytes())
    version = hashlib.sha256(document).hexdigest()
    return document.replace(b'name="frontend-asset-version" content=""',
                            f'name="frontend-asset-version" content="{version}"'.encode("ascii"), 1), version


_MAX_BODY_BYTES = 128 * 1024
# Transport cleanup has its own fixed budget, independent of the endpoint's
# accepted payload limit. Modestly oversized requests still receive their 413.
_MAX_REJECT_DRAIN_BYTES = MAX_MESSAGE_BODY_BYTES + 1024 * 1024

_UI_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ribbon Field · Coordination</title>
<meta name="color-scheme" content="light dark">
<script src="/theme.js"></script>
<link rel="stylesheet" href="/styles.css">
<link rel="stylesheet" href="/theme.css">
</head>
<body class="monitor-page">
<header class="monitor-header"><a class="monitor-brand" href="/">rf <span>Ribbon Field</span></a><span class="monitor-heading">Coordination monitor</span><a class="monitor-back" href="/">← Workspace</a><a href="/settings" target="ribbon-field-settings">Settings</a><span class="muted" id="health" role="status">Loading…</span></header>
<div class="shell"><nav aria-label="Process tree"><div class="tree-tools"><p class="label">Process tree</p><select id="sort" aria-label="Sort process tree"><option value="last_activity">Last activity</option><option value="created">Created</option><option value="name">Name</option></select></div><div id="tree"><div class="empty" role="status">Loading agent processes…</div></div></nav><main id="detail"><div class="empty">Select a process to see its activity.</div></main></div>
<script src="/navigation.js"></script>
<script src="/markdown.js"></script>
<script>
const tree=document.getElementById('tree'),detail=document.getElementById('detail'),health=document.getElementById('health'),sortControl=document.getElementById('sort');const pageQuery=new URLSearchParams(location.search),allowedSorts=['last_activity','created','name'];let snapshot={parents:[]},selected=null,tab='output',sortKey=allowedSorts.includes(pageQuery.get('sort'))?pageQuery.get('sort'):'last_activity';sortControl.value=sortKey;
const esc=v=>String(v??'—').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const messageHTML=m=>{const state=m.delivered_at?'delivered':'pending delivery',sender=m.sender_name||m.sender_session_id;return `<article class="message"><div class="message-meta">${esc(m.created_at)} ${esc(m.classification)} · ${state}<br>From: ${esc(sender)}<br>Thread: ${esc(m.thread_id)}</div><div class="markdown">${messageMarkdown.render(m.body)}</div></article>`};
function allNodes(){const nodes=[];for(const p of snapshot.parents){nodes.push({kind:'parent',id:p.session_id,data:p});for(const c of p.children)nodes.push({kind:'child',id:c.delegation_id,data:c,parent:p});}return nodes}
function renderTree(){const nodes=allNodes();if(!nodes.some(n=>n.id===selected))selected=nodes.length?nodes[0].id:null;tree.innerHTML=nodes.map(n=>{const count=n.data.pending_delivery_count||0,status=n.data.display_status+(count?' · '+count+' pending':'');return `<button class="node ${n.kind==='child'?'child ':''}${selected===n.id?'selected':''}" aria-current="${selected===n.id?'true':'false'}" data-id="${esc(n.id)}"><span class="dot ${esc(n.data.display_status)}"></span><span><span class="name">${esc(n.kind==='parent'?(n.data.name||n.data.client+' parent'):(n.data.name||n.data.client+' · '+(n.data.bead_id||n.data.delegation_id)))}</span><span class="task">${esc(n.kind==='parent'?n.data.activity:n.data.instructions)}</span></span><span class="state">${esc(status)}</span></button>`}).join('')||'<div class="empty">No delegations found.</div>';tree.querySelectorAll('button').forEach(b=>b.onclick=()=>{selected=b.dataset.id;renderTree();renderDetail()})}
function renderDetail(){const node=allNodes().find(n=>n.id===selected);if(!node){detail.innerHTML='<div class="empty">No process selected.</div>';return}const d=node.data;const isChild=node.kind==='child';const history=(d.messages||[]).map(messageHTML).join('')||'<div class="empty">No received messages.</div>';const panes=isChild?{output:d.output||'No output captured yet.',messages:history,activity:`Delegation: ${d.delegation_id}\nParent: ${d.parent_session_id}\nChild session: ${d.child_session_id||'not attached'}\nRuntime: ${d.runtime_kind}\nSupervisor PID: ${d.supervisor_pid||'—'}\nChild PID: ${d.child_pid||'—'}\nCreated: ${d.created_at}\nLast activity: ${d.last_activity_at}`}:{output:'',messages:history,activity:`Session: ${d.session_id}\nClient: ${d.client}\nPresence: ${d.presence}\nActivity: ${d.activity}\nCreated: ${d.created_at}\nLast activity: ${d.last_activity_at}`};const childOverview=!isChild&&tab==='output'?`<div class="child-overview">${(d.children||[]).map(c=>{const childName=c.name||c.client+' · '+(c.bead_id||c.delegation_id),output=(c.output||'No output captured yet.').slice(-2000);return `<button class="child-card" data-child="${esc(c.delegation_id)}"><span class="child-card-head"><span class="name">${esc(childName)}</span><span class="state">${esc(c.display_status)}</span></span><span class="task">${esc(c.instructions)}</span><pre>${esc(output)}</pre></button>`}).join('')||'<div class="empty">This parent has no delegated children.</div>'}</div>`:(tab==='messages'?history:`<pre>${esc(panes[tab])}</pre>`);detail.innerHTML=`<div class="head"><div><h1>${esc(isChild?(d.name||d.client+' · '+(d.bead_id||d.delegation_id)):(d.name||d.client+' parent'))}</h1><div class="muted">${esc(isChild?d.instructions:d.cwd)}</div></div><span>${esc(d.display_status)}</span></div><div class="facts"><div class="fact"><small>${isChild?(d.bead_id?'Bead':'Delegation'):'Session'}</small><span>${esc(isChild?(d.bead_id||d.delegation_id):d.session_id)}</span></div><div class="fact"><small>${isChild?'Scope':'Activity'}</small><span>${esc(isChild?(d.write_scope||[]).join(', '):d.activity)}</span></div><div class="fact"><small>${isChild?'Runtime':'Children'}</small><span>${esc(isChild?d.runtime_kind:d.children.length)}</span></div></div><div class="tabs">${['output','messages','activity'].map(t=>`<button class="${tab===t?'selected':''}" aria-pressed="${tab===t}" data-tab="${t}">${t[0].toUpperCase()+t.slice(1)}</button>`).join('')}</div>${childOverview}`;detail.querySelectorAll('.tabs button').forEach(b=>b.onclick=()=>{tab=b.dataset.tab;renderDetail()});detail.querySelectorAll('.child-card').forEach(b=>b.onclick=()=>{selected=b.dataset.child;tab='output';renderTree();renderDetail()})}
let refreshing=false,refreshTimer;
async function refresh(){if(refreshing)return;clearTimeout(refreshTimer);refreshing=true;const controller=new AbortController(),timeout=setTimeout(()=>controller.abort(),30000);try{const apiQuery=new URLSearchParams();for(const key of ['parent','cwd']){const value=pageQuery.get(key);if(value)apiQuery.set(key,value)}apiQuery.set('sort',sortKey);const response=await fetch('/api/snapshot?'+apiQuery.toString(),{cache:'no-store',signal:controller.signal});if(!response.ok)throw new Error(await response.text());snapshot=await response.json();const repository=snapshot.repository?' · '+snapshot.repository.split('/').pop():'';health.textContent=`runtime healthy · ${snapshot.process_count} processes${repository}`;renderTree();renderDetail()}catch(error){health.textContent='runtime unavailable · retrying';if(!snapshot.parents.length){tree.innerHTML='<div class="empty" role="status">Unable to load processes. Retrying…</div>';detail.innerHTML='<div class="empty">'+esc(error.name==='AbortError'?'The monitor request timed out.':error.message||'Unable to reach the coordination server.')+'</div>';}console.error(error)}finally{clearTimeout(timeout);refreshing=false;refreshTimer=setTimeout(refresh,1500)}}
sortControl.onchange=()=>{sortKey=sortControl.value;refresh()};
refresh();
</script>
</body>
</html>
"""


def _display_status(delegation: dict[str, Any], child: dict[str, Any] | None) -> str:
    status = str(delegation["status"])
    if status in {"completed", "failed", "launching", "launched"}:
        return status
    if child is None:
        return status
    if child["presence"] != "online":
        return str(child["presence"])
    if child["turn_active"]:
        return "running"
    return str(child["activity"])


def _delegation_output(
    store: CoordinationStore,
    delegation: dict[str, Any],
    *,
    max_bytes: int,
) -> str:
    output = read_delegation_output(
        store,
        str(delegation["delegation_id"]),
        max_bytes=max_bytes,
    )
    if output:
        return output
    if delegation["runtime_kind"] != "zellij" or delegation["status"] not in {
        "completed",
        "failed",
    }:
        return ""
    note = "[No terminal snapshot was captured before this Zellij pane ended.]"
    result = delegation["result_message"] or delegation["error"]
    if result:
        return f"{note}\n\nFinal result:\n{result}"
    return note


def _latest_timestamp(*values: str | None) -> str | None:
    available = [value for value in values if value]
    return max(available) if available else None


def _sort_nodes(
    nodes: list[dict[str, Any]], *, sort_by: str, parent: bool
) -> list[dict[str, Any]]:
    if sort_by == "name":
        return sorted(
            nodes,
            key=lambda item: str(
                item["name"]
                or (
                    f"{item['client']} parent"
                    if parent
                    else f"{item['client']} · {item['bead_id'] or item['delegation_id']}"
                )
            ).casefold(),
        )
    field = "created_at" if sort_by == "created" else "last_activity_at"
    return sorted(nodes, key=lambda item: item[field] or "", reverse=True)


def build_snapshot(
    store: CoordinationStore,
    *,
    parent_session_id: str | None = None,
    cwd: str | None = None,
    sort_by: str = "last_activity",
    output_bytes: int = DEFAULT_OUTPUT_BYTES,
) -> dict[str, Any]:
    normalized_sort = sort_by.strip().replace("-", "_")
    if normalized_sort not in SORT_KEYS:
        raise CoordinationError("UI sort must be name, created, or last_activity.")
    repository = str(Path(cwd).expanduser().resolve()) if cwd else None
    delegations = store.list_delegations(
        parent_session_id=parent_session_id,
        include_terminal=True,
    )
    if repository is not None:
        delegations = [item for item in delegations if matches_workspace(item["cwd"], repository)]
    parent_ids = sorted({str(item["parent_session_id"]) for item in delegations})
    if parent_session_id is None:
        child_ids = {item["child_session_id"] for item in delegations}
        parent_ids = sorted(set(parent_ids) | {
            item["session_id"] for item in store.list_sessions()
            if item["session_id"] not in child_ids and matches_workspace(item["cwd"], repository)
        })
    if parent_session_id is not None and parent_session_id not in parent_ids:
        requested_parent = store.get_session(parent_session_id)
        if matches_workspace(requested_parent["cwd"], repository):
            parent_ids.append(parent_session_id)
    parents: list[dict[str, Any]] = []
    process_count = 0
    for parent_id in parent_ids:
        parent = store.get_session(parent_id)
        parent_messages = store.inbox(
            parent_id,
            include_delivered=True,
            mark_delivered=False,
        )
        children: list[dict[str, Any]] = []
        for delegation in delegations:
            if delegation["parent_session_id"] != parent_id:
                continue
            child = None
            child_messages: list[dict[str, Any]] = []
            if delegation["child_session_id"]:
                try:
                    child = store.get_session(str(delegation["child_session_id"]))
                    child_messages = store.inbox(
                        child["session_id"],
                        include_delivered=True,
                        mark_delivered=False,
                    )
                except CoordinationError:
                    child = None
            last_activity_at = _latest_timestamp(
                delegation["updated_at"],
                delegation["runtime_started_at"],
                delegation["runtime_exited_at"],
                child["last_seen_at"] if child else None,
            )
            children.append(
                {
                    **delegation,
                    "name": delegation["name"] or (child["name"] if child else None),
                    "child": child,
                    "messages": child_messages,
                    "output": _delegation_output(
                        store,
                        delegation,
                        max_bytes=output_bytes,
                    ),
                    "display_status": _display_status(delegation, child),
                    "last_activity_at": last_activity_at,
                    "pending_delivery_count": sum(
                        message["delivered_at"] is None and message["classification"] in {"action_required", "deferred"} and not message.get("suppressed_at") for message in child_messages
                    ),
                }
            )
        children = _sort_nodes(children, sort_by=normalized_sort, parent=False)
        parent_last_activity = _latest_timestamp(
            parent["last_seen_at"],
            *(child["last_activity_at"] for child in children),
        )
        parents.append(
            {
                **parent,
                "created_at": parent["started_at"],
                "last_activity_at": parent_last_activity,
                "messages": parent_messages,
                "pending_delivery_count": sum(
                    message["delivered_at"] is None and message["classification"] in {"action_required", "deferred"} and not message.get("suppressed_at") for message in parent_messages
                ),
                "children": children,
                "display_status": (
                    "active" if parent["turn_active"] else parent["activity"]
                ),
            }
        )
        process_count += 1 + len(children)
    parents = _sort_nodes(parents, sort_by=normalized_sort, parent=True)
    return {
        "parents": parents,
        "process_count": process_count,
        "repository": repository,
        "sort_by": normalized_sort,
    }


def _validate_loopback(host: str) -> None:
    if host == "localhost":
        return
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise CoordinationError(
            "Ribbon Field UI host must be localhost or a loopback IP address."
        ) from exc
    if not address.is_loopback:
        raise CoordinationError("Ribbon Field UI only binds to loopback addresses.")


# Remote devices reach the runtime over Tailscale, often through a relay or a
# cellular link. JSON compresses about fourfold; loopback reads skip the work.
_COMPRESSIBLE_BYTES = 16 * 1024


def accepts_gzip(header: str) -> bool:
    """Whether Accept-Encoding permits gzip; an explicit gzip entry overrides a wildcard."""
    qualities = {}
    for entry in (header or "").split(","):
        name, _, parameters = entry.strip().partition(";")
        name = name.strip().lower()
        if name not in {"gzip", "*"}:
            continue
        quality = 1.0
        parameter = parameters.strip().lower().replace(" ", "")
        if parameter.startswith("q="):
            try:
                quality = float(parameter[2:])
            except ValueError:
                quality = 0.0
        qualities[name] = quality
    return qualities.get("gzip", qualities.get("*", 0.0)) > 0


def gzip_entity_tag(tag: str) -> str:
    """The strong validator of a representation's gzip coding (RFC 9110 section 8.8.3.3)."""
    return tag[:-1] + '-gzip"' if tag.endswith('"') else tag + "-gzip"


_ENTITY_TAG = re.compile(r'\s*(?:W/)?("[\x21\x23-\x7e\x80-\xff]*")\s*(?:,|$)')


def entity_tag_matches(header: str | None, tag: str) -> bool:
    """Weakly compare If-None-Match with one selected representation's validator (RFC 9110 section 13.1.2)."""
    header = (header or "").strip()
    if header == "*":
        return True
    position = 0
    while position < len(header):
        match = _ENTITY_TAG.match(header, position)
        if match is None:
            return False
        if match.group(1) == tag:
            return True
        position = match.end()
    return False


def browser_content_policy(path, status, content_type, origin, authorized):
    parsed = urlparse(path)
    query = parse_qs(parsed.query)
    openui_frame = (status == HTTPStatus.OK and content_type.startswith("text/html")
                    and parsed.path == "/openui-frame.html")
    html_preview = (status == HTTPStatus.OK and content_type.startswith("text/html")
                    and parsed.path.startswith("/api/browser/html-preview-content/"))
    from .html_preview import PREVIEW_CSP
    # WebKit resolves 'self' to the sandbox's opaque origin and
    # blocks even this document's own scripts/styles. Pin assets to
    # the validated server origin instead; the frame stays opaque.
    embedded = (status == HTTPStatus.OK and content_type.startswith("text/html")
                and ((parsed.path == "/" and query.get("pane") == ["1"])
                     or (parsed.path in {"/settings", "/usage", "/usage/coordination", "/activity", "/html-preview"} and query.get("embedded") == ["1"]))
                and authorized)
    frame_policy = "SAMEORIGIN" if embedded or openui_frame or html_preview else "DENY"
    content_policy = (PREVIEW_CSP if html_preview else
         f"default-src 'none'; script-src {origin}; style-src {origin} 'unsafe-inline'; "
         "img-src data:; connect-src 'none'; frame-src 'none'; base-uri 'none'; "
         "form-action 'none'; frame-ancestors 'self'; sandbox allow-scripts"
         if openui_frame else "default-src 'self'; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; frame-ancestors "
        + ("'self'" if embedded else "'none'"))
    return {"X-Frame-Options": frame_policy, "Content-Security-Policy": content_policy}


class _NotificationBroadcaster:
    """Single shared in-process notification fan-out signaled on DatabaseWriter commits."""

    MIN_INTERVAL_SECONDS = 1.0

    def __init__(self, store: CoordinationStore, sessions: BrowserSessions | None) -> None:
        self.store = store
        self.sessions = sessions
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._subscribers = 0
        self._generation = 0
        self._cursor = 0
        self._recent_completions: deque[tuple[int, dict[str, Any]]] = deque(maxlen=500)
        self._snapshot: dict[str, Any] | None = None
        self._error: sqlite3.OperationalError | None = None
        self._force_poll = False
        self._stopped = False
        self._worker: threading.Thread | None = None

    def _poll_once(self) -> tuple[dict[str, Any] | None, sqlite3.OperationalError | None]:
        if self.sessions is None or self.sessions.closed:
            return None, None
        try:
            completions = self.sessions.completions_after(self._cursor)
            with self.store.reading(), self.store._connection() as db:
                msg_seq = db.execute("SELECT COALESCE(MAX(seq), 0) FROM message_changes").fetchone()[0]
                send_seq = db.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
            snoozes = self.sessions.snooze_notifications()
            approvals = self.sessions.approval_notifications()
            new_seq = completions["seq"]
            new_events = completions.get("events") or []
            with self._condition:
                for item in new_events:
                    item_id = item.get("id") if isinstance(item, dict) else None
                    self._recent_completions.append((item_id if isinstance(item_id, int) else new_seq, item))
                self._cursor = new_seq
                history_items = list(self._recent_completions)
            return {
                "completion_seq": new_seq,
                "recent_completions": history_items,
                "message_seq": msg_seq,
                "send_seq": send_seq,
                "snoozes": snoozes,
                "approvals": approvals,
            }, None
        except sqlite3.OperationalError as exc:
            return None, exc

    def _run(self) -> None:
        writer = self.store._writer
        next_allowed = 0.0
        while True:
            with self._condition:
                if self._stopped or self._subscribers <= 0 or self.sessions is None or self.sessions.closed:
                    self._worker = None
                    return
                forced = self._force_poll
                self._force_poll = False
            if not forced:
                delay = next_allowed - time.monotonic()
                if delay > 0:
                    with writer.commit_condition:
                        if not self._force_poll:
                            writer.commit_condition.wait(timeout=delay)
                    continue
            poll_started = time.monotonic()
            snap, err = self._poll_once()
            next_allowed = poll_started + self.MIN_INTERVAL_SECONDS
            with self._condition:
                self._snapshot = snap
                self._error = err
                self._generation += 1
                self._condition.notify_all()
            if self.sessions is not None and not self.sessions.closed:
                with self.sessions.events_changed:
                    self.sessions.events_changed.notify_all()
            with writer.commit_condition:
                remaining = max(0.0, next_allowed - time.monotonic())
                if not self._stopped and not self._force_poll:
                    writer.commit_condition.wait(timeout=max(remaining, 1.0))

    def subscribe(self) -> tuple[int, dict[str, Any] | None]:
        with self._condition:
            self._subscribers += 1
            self._force_poll = True
            gen = self._generation
            if not self._stopped and (self._worker is None or not self._worker.is_alive()):
                self._worker = threading.Thread(
                    target=self._run, name="rf-notification-broadcaster", daemon=True
                )
                self._worker.start()
        with self.store._writer.commit_condition:
            self.store._writer.commit_condition.notify_all()
        return gen, None

    def unsubscribe(self) -> None:
        with self._condition:
            self._subscribers = max(0, self._subscribers - 1)
            if self._subscribers == 0:
                self._snapshot = None
        with self.store._writer.commit_condition:
            self.store._writer.commit_condition.notify_all()

    def latest(self, seen_generation: int) -> tuple[int, dict[str, Any] | None]:
        with self._condition:
            if self._error is not None:
                raise self._error
            if self._generation == seen_generation:
                return seen_generation, None
            return self._generation, self._snapshot

    def close(self) -> None:
        with self._condition:
            self._stopped = True
            self._condition.notify_all()
        with self.store._writer.commit_condition:
            self.store._writer.commit_condition.notify_all()
        worker = self._worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=2)


def _handler(
    store: CoordinationStore,
    parent_session_id: str | None,
    cwd: str | None,
    browser_sessions: BrowserSessions | None = None,
    csrf_token: str = "",
    remote_access: RemoteAccess | None = None,
    web_push: WebPush | None = None,
    native_push: NativePush | None = None,
    provider_limits: ProviderLimits | None = None,
    coordination_metrics: CoordinationMetrics | None = None,
    notification_broadcaster: _NotificationBroadcaster | None = None,
) -> type[BaseHTTPRequestHandler]:
    views = ViewStore(store)
    navigation = NavigationStore(store)
    speech = Speech(store.database_path)
    jev = JevSettings(store.database_path)
    broadcaster = notification_broadcaster or _NotificationBroadcaster(store, browser_sessions)
    error_alerts = UiErrorAlertLedger(store)
    provider_limits = provider_limits or (ProviderLimits(browser_sessions) if browser_sessions is not None else None)
    coordination_metrics = coordination_metrics or (CoordinationMetrics(store.database_path, browser_sessions.cwd)
                                                    if browser_sessions is not None else None)

    class Handler(BaseHTTPRequestHandler):
        def _start_metrics(self, method):
            path = urlparse(self.path).path
            operation = None
            if method == "POST" and path.endswith("/messages"):
                operation = "send_acceptance"
            elif path.endswith("/search"):
                operation = "search"
            elif method == "GET" and path == "/api/browser/threads":
                operation = "thread_list"
            elif method == "GET" and path == "/api/browser/coordination-metrics":
                operation = "coordination_metrics"
            elif method == "GET" and path.startswith("/api/browser/threads/") and path.endswith("/sidecars"):
                operation = "sidecar_status"
            elif method == "GET" and path.startswith("/api/browser/threads/"):
                operation = "thread_detail"
            elif method == "GET" and path.startswith("/api/browser/conversations/") and path.endswith("/open"):
                operation = "conversation_open"
            elif method == "GET" and path.startswith("/api/browser/conversations/") and "/images/" in path:
                operation = "conversation_image"
            elif method == "GET" and path.startswith("/api/browser/sessions/"):
                operation = "conversation_read"
            self._metric_operation = operation
            self._metric_started = time.monotonic()

        def _static_asset(self, parsed) -> None:
            web_root = _WEB_ROOT.resolve()
            try:
                candidate = (_WEB_ROOT / parsed.path.lstrip("/")).resolve()
            except (OSError, RuntimeError, ValueError):
                self._send(HTTPStatus.NOT_FOUND, "application/json; charset=utf-8", b'{"error":"not found"}')
                return
            if candidate == web_root or not candidate.is_relative_to(web_root) or not candidate.is_file():
                self._send(HTTPStatus.NOT_FOUND, "application/json; charset=utf-8", b'{"error":"not found"}')
                return
            body = candidate.read_bytes()
            version = parse_qs(parsed.query).get("v")
            policy = "no-store"
            if version and version == [hashlib.sha256(body).hexdigest()]:
                policy = "private, max-age=31536000, immutable"
            if parsed.path.endswith(".map"):
                content_type = "application/json"
            elif parsed.path.startswith("/dist/") and parsed.path.endswith(".js"):
                content_type = "application/javascript"
            elif parsed.path.endswith(".js"):
                content_type = "text/javascript"
            else:
                content_type = "text/css"
            self._send(HTTPStatus.OK, content_type + "; charset=utf-8", body, cache_control=policy)

        def _send(self, status: HTTPStatus, content_type: str, body: bytes, *, cookie: str | None = None,
                  entity_tag: str | None = None, cache_control: str = "no-store", alert_recorded: bool = False) -> None:
            operation = getattr(self, "_metric_operation", None)
            if operation:
                processing_ms = (time.monotonic() - self._metric_started) * 1000
                store._writer.record_request(operation, processing_ms, int(status))
                self._metric_operation = None
            negotiable = (content_type.startswith("application/json") and getattr(self, "headers", None) is not None
                          and self._remote_request())
            # A 304 carries the validator its route already selected.
            encoded = status != HTTPStatus.NOT_MODIFIED and self._gzip_selected(content_type, len(body))
            if encoded:
                body = gzip.compress(body, compresslevel=5, mtime=0)
                entity_tag = entity_tag and gzip_entity_tag(entity_tag)
            try:
                self.send_response(status.value)
                if operation == "send_acceptance":
                    self.send_header("Server-Timing", f"submission;dur={processing_ms:.3f}")
                self.send_header("Content-Type", content_type)
                if status != HTTPStatus.NOT_MODIFIED:
                    self.send_header("Content-Length", str(len(body)))
                if encoded:
                    self.send_header("Content-Encoding", "gzip")
                if negotiable:
                    self.send_header("Vary", "Accept-Encoding")
                self.send_header("Cache-Control", cache_control)
                if entity_tag:
                    self.send_header("ETag", entity_tag)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                if alert_recorded:
                    # The interface reports only the alerts no response recorded.
                    self.send_header("X-Agent-Coord-Alert-Recorded", "1")
                if cookie:
                    self.send_header("Set-Cookie", cookie)
                path = getattr(self, "path", "")
                html = content_type.startswith("text/html")
                origin = ""
                if html and urlparse(path).path == "/openui-frame.html":
                    origin = remote_access.origin if self._remote_request() else "http://" + self.headers.get("Host", "")
                for name, value in browser_content_policy(path, status, content_type, origin, html and self._authorized()).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)
                # Finish bounded uploads rejected before parsing. Closing with unread
                # request bytes can reset the socket and hide the 4xx from clients.
                if (status.value >= 400 and getattr(self, "command", "") == "POST"
                        and not getattr(self, "_body_read", False)):
                    self.wfile.flush()
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                        if 0 < length <= _MAX_REJECT_DRAIN_BYTES and not self.headers.get("Transfer-Encoding"):
                            self.connection.settimeout(1)
                            self.rfile.read(length)
                    except (ValueError, OSError):
                        pass
            except OSError as exc:
                if exc.errno not in _CLIENT_DISCONNECT_ERRNOS:
                    raise
                self.close_connection = True

        def _send_output_file(self, handle, offset: int, length: int | None) -> None:
            """Stream a byte range of a verified open stored output without reading it into memory."""
            with handle:
                size = os.fstat(handle.fileno()).st_size
                start = min(offset, size)
                count = size - start if length is None else min(length, size - start)
                operation = getattr(self, "_metric_operation", None)
                if operation:
                    store._writer.record_request(operation, (time.monotonic() - self._metric_started) * 1000, 200)
                    self._metric_operation = None
                try:
                    self.send_response(HTTPStatus.OK.value)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(count))
                    self.send_header("X-Agent-Coord-Output-Bytes", str(size))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Referrer-Policy", "no-referrer")
                    for name, value in browser_content_policy(getattr(self, "path", ""), HTTPStatus.OK,
                                                              "text/plain", "", False).items():
                        self.send_header(name, value)
                    self.end_headers()
                    handle.seek(start)
                    remaining = count
                    while remaining > 0:
                        chunk = handle.read(min(remaining, 1 << 20))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                except OSError as exc:
                    if exc.errno not in _CLIENT_DISCONNECT_ERRNOS:
                        raise
                    self.close_connection = True

        def do_GET(self) -> None:
            self._start_metrics("GET")
            if not self._valid_host():
                self._json(HTTPStatus.FORBIDDEN, {"error": "Invalid host."})
                return
            parsed = urlparse(self.path)
            if self._external_work_path(parsed.path):
                self._external_work()
                return
            if parsed.path == "/api/browser/integrations/stoic":
                if self._integration_authorized():
                    self._integration_response()
                return
            # Installers may fetch app identity without browser cookies. Expose
            # only these fixed, non-sensitive assets after validating the host.
            install_assets = {
                "/manifest.webmanifest": "application/manifest+json",
                "/app-icons/apple-touch-icon.png": "image/png",
                "/app-icons/icon-192.png": "image/png",
                "/app-icons/icon-512.png": "image/png",
                "/push-worker.js": "text/javascript; charset=utf-8",
                # Opaque-origin OpenUI frames cannot send SameSite=Strict pairing
                # cookies for their subresources. These fixed, non-sensitive
                # runtime files are public; thread content still requires auth.
                "/openui-frame.html": "text/html; charset=utf-8",
                "/openui-frame.js": "text/javascript; charset=utf-8",
                "/vendor/openui/openui-bundle.min.js": "text/javascript; charset=utf-8",
                "/vendor/openui/openui-styles.css": "text/css; charset=utf-8",
            }
            if parsed.path in install_assets:
                self._send(HTTPStatus.OK, install_assets[parsed.path],
                           (_WEB_ROOT / parsed.path[1:]).read_bytes())
                return
            if self._remote_request() and (parsed.path == "/pair" or (parsed.path == "/" and not self._authorized())):
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", PAIR_PAGE)
                return
            if not self._authorized():
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Pair this device using a fresh link from your Mac."})
                return
            if parsed.path == "/html-preview":
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", (_WEB_ROOT / "html-preview.html").read_bytes())
                return
            if parsed.path in {"/html-preview.js", "/html-preview.css"}:
                self._static_asset(parsed)
                return
            if parsed.path == "/api/browser/native-push/status" and native_push is not None:
                device = remote_access.device_id(self.headers.get("Cookie", "")) if self._remote_request() else None
                if device is None:
                    self._json(HTTPStatus.FORBIDDEN, {"error": "Enable notifications on a paired remote device."})
                else:
                    self._json(HTTPStatus.OK, native_push.status(device))
                return
            if parsed.path == "/api/browser/push/status" and web_push is not None:
                device = remote_access.device_id(self.headers.get("Cookie", "")) if self._remote_request() else None
                if device is None:
                    self._json(HTTPStatus.FORBIDDEN, {"error": "Enable phone notifications on a paired remote device."})
                else:
                    self._json(HTTPStatus.OK, web_push.status(device))
                return
            if parsed.path in {"/scratchpad.js", "/project-scratchpad.js", "/project-scratchpad.css", "/atlas.js", "/atlas.css", "/atlas-layout.js", "/overview-layout.js", "/working-set.js", "/working-set.css", "/agent-tree.js", "/agent-tree.css"}:
                self._static_asset(parsed)
                return
            if parsed.path == "/push-notifications.js":
                self._static_asset(parsed)
                return
            if parsed.path in {"/openui.js", "/openui.css"}:
                self._static_asset(parsed)
                return
            if parsed.path == "/api/remote/status":
                if not self._local_request():
                    self._json(HTTPStatus.FORBIDDEN, {"error": "Manage remote access on your Mac."})
                elif remote_access is not None:
                    self._json(HTTPStatus.OK, remote_access.status(probe=True))
                else:
                    self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Remote access is unavailable."})
                return
            if parsed.path == "/":
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", _workspace_document(_WEB_ROOT)[0])
                return
            if parsed.path == "/settings":
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", (_WEB_ROOT / "settings.html").read_bytes())
                return
            if parsed.path == "/usage":
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", (_WEB_ROOT / "provider-usage.html").read_bytes())
                return
            if parsed.path == "/usage/coordination":
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", (_WEB_ROOT / "coordination-metrics.html").read_bytes())
                return
            if parsed.path in {"/coordination-metrics.js", "/coordination-metrics.css"}:
                self._static_asset(parsed)
                return
            if parsed.path == "/activity":
                self._send(HTTPStatus.OK, "text/html; charset=utf-8", (_WEB_ROOT / "activity.html").read_bytes())
                return
            if parsed.path in {"/activity.js", "/activity.css", "/activity-collector.js"}:
                self._static_asset(parsed)
                return
            if parsed.path in {"/provider-usage.js", "/provider-usage.css"}:
                self._static_asset(parsed)
                return
            if parsed.path in {"/settings.js", "/settings.css", "/jev.js", "/jev.css", "/thread-usage.js", "/context-lifecycle.js", "/context-lifecycle.css"}:
                self._static_asset(parsed)
                return
            if parsed.path in {"/reviews.js", "/reviews.css", "/sidecars.js", "/sidecars.css", "/asks.js", "/asks.css", "/transient-notice.js", "/error-alerts.js", "/send-work.js", "/send-work.css", "/dispatcher-workspace.js", "/dispatcher-workspace.css", "/dispatch.js", "/dispatch.css", "/thread-actions.js", "/view-drops.js", "/speech.js", "/speech.css", "/agent-messages.js", "/agent-messages.css", "/thread-mentions.js", "/thread-mentions.css", "/conversation-search.js", "/conversation-search.css"}:
                self._static_asset(parsed)
                return
            if parsed.path in {"/dist/app.js", "/dist/app.css", "/dist/app.js.map", "/dist/app.css.map", "/tokens.css"}:
                self._static_asset(parsed)
                return
            if parsed.path in {"/folders.js", "/folders.css", "/theme.js", "/theme.css", "/app.js", "/schedules.js", "/model-picker.js", "/permission-menu.js", "/response-actions.js", "/conversation-scroll.js", "/mobile-chat.js", "/roll-up.js", "/navigation.js", "/markdown.js", "/thread-groups.js", "/notifications.js", "/organization.js", "/styles.css", "/thread-hover.js", "/thread-hover.css", "/filter-menu.js", "/filter-menu.css", "/image-attachments.js", "/slash-commands.js", "/image-attachments.css", "/views.js", "/views.css", "/remote-access.js", "/remote-access.css", "/thread-panes.js", "/thread-panes.css", "/thread-tabs.js", "/thread-tabs.css"}:
                self._static_asset(parsed)
                return
            if parsed.path == "/monitor":
                self._send(
                    HTTPStatus.OK,
                    "text/html; charset=utf-8",
                    _UI_HTML.encode(),
                )
                return
            if parsed.path.startswith("/api/browser/") and browser_sessions is not None:
                try:
                    route = parsed.path.removeprefix("/api/browser/")
                    if route in {"config", "organization", "asks", "sessions", "threads", "views",
                                 "activity", "activity/settings", "activity/history", "workspaces/scratchpad"} or route.startswith(("threads/", "sessions/", "projects/", "conversations/")):
                        # Sidecar receipts still perform explicit stale-request
                        # reconciliation; they have a separate mutation boundary.
                        with (nullcontext() if route.endswith(("/sidecars", "/public-output/events")) else store.reading()):
                            self._browser_get(parsed)
                    else:
                        self._browser_get(parsed)
                except BrowserBusyError as exc:
                    status = (HTTPStatus.SERVICE_UNAVAILABLE if "Runtime maintenance is pausing new work" in str(exc)
                              else HTTPStatus.CONFLICT)
                    self._json(status, {"error": str(exc)}, error=exc)
                except CoordinationError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, error=exc)
                except sqlite3.OperationalError as exc:
                    self._database_busy(exc)
                return
            if parsed.path == "/api/snapshot":
                query = parse_qs(parsed.query)
                requested_parent = query.get("parent", [None])[0]
                requested_cwd = query.get("cwd", [None])[0]
                requested_sort = query.get("sort", ["last_activity"])[0]
                selected_parent = requested_parent or parent_session_id
                selected_cwd = requested_cwd or cwd
                try:
                    payload = build_snapshot(
                        store,
                        parent_session_id=selected_parent,
                        cwd=selected_cwd,
                        sort_by=requested_sort,
                    )
                except CoordinationError as exc:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, error=exc)
                    return
                self._send(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    json.dumps(payload, sort_keys=True).encode(),
                )
                return
            self._send(
                HTTPStatus.NOT_FOUND,
                "application/json; charset=utf-8",
                b'{"error":"not found"}',
            )

        def _stream_events(self, sequence, completion_sequence, image_references=False):
            with store.reading():
                message_sequence = message_cursor(store)
                send_sequence, _ = message_sends(store)
            seen_gen, initial_snap = broadcaster.subscribe()
            first_pass = initial_snap is not None
            web_root = None
            try:
                while not browser_sessions.closed:
                    batch = browser_sessions.events_after(sequence, timeout=1)
                    if browser_sessions.closed or not self._authorized():
                        return
                    sequence = batch["seq"]
                    batch.update(completions=[], completionSeq=completion_sequence)
                    if first_pass:
                        snap = initial_snap
                        first_pass = False
                    else:
                        seen_gen, snap = broadcaster.latest(seen_gen)
                    if snap is not None:
                        changes: list[dict] = []
                        if snap["completion_seq"] > completion_sequence:
                            recent = snap.get("recent_completions") or []
                            if recent and completion_sequence >= recent[0][0] - 1:
                                batch["completions"] = [ev for s, ev in recent if s > completion_sequence]
                                completion_sequence = snap["completion_seq"]
                                batch["completionSeq"] = completion_sequence
                            else:
                                completions = browser_sessions.completions_after(completion_sequence)
                                completion_sequence = completions["seq"]
                                batch["completions"] = completions["events"]
                                batch["completionSeq"] = completion_sequence
                        if snap["message_seq"] > message_sequence:
                            message_sequence, msg_events = message_changes(
                                store, message_sequence, browser_sessions.cwd
                            )
                            changes.extend(msg_events)
                        if snap["send_seq"] > send_sequence:
                            send_sequence, send_events = message_sends(
                                store, send_sequence, browser_sessions.cwd
                            )
                            changes.extend(send_events)
                        batch["events"].extend(changes)
                        batch["snoozes"] = snap["snoozes"]
                        batch["approvals"] = snap["approvals"]
                    # The desktop can attach a new asset root without restarting this stream.
                    if web_root != _WEB_ROOT:
                        web_root = _WEB_ROOT
                        batch["frontendAssetVersion"] = _workspace_document(web_root)[1]
                    self._event_batch(batch, image_references)
            finally:
                broadcaster.unsubscribe()

        def _write_event(self, payload: dict, cursor: str | int) -> None:
            # A connection can break mid-payload. Send the resume ID only after the entire data line.
            self.wfile.write(f"data: {json.dumps(payload)}\nid: {cursor}\n\n".encode())

        def _event_batch(self, batch: dict, image_references: bool = False) -> None:
            if image_references:
                from .conversation_images import externalize_event
                batch["events"] = [externalize_event(event) for event in batch["events"]]
            cursor = f"{batch['seq']}:{batch['completionSeq']}"
            batch["serverSentAt"] = time.time() * 1000
            self._write_event(batch, cursor)
            self.wfile.flush()

        def _public_output(self, route, query):
            """One exact conversation; never serialize a raw event or error."""
            parts = route.split("/")
            if (len(parts) not in {3, 4} or parts[0] != "sessions" or parts[2] != "public-output"
                    or (len(parts) == 4 and parts[3] != "events")):
                self._json(HTTPStatus.NOT_FOUND, {"error": "Public output route not found."})
                return
            thread_id = unquote(parts[1])
            stream = len(parts) == 4
            try:
                if set(query) - ({"after"} if stream else set()) or any(len(v) != 1 for v in query.values()):
                    raise ValueError
                if not stream:
                    result = browser_sessions.public_output.snapshot(thread_id)
                else:
                    cursor = self.headers.get("Last-Event-ID") or query.get("after", [None])[0]
                    if cursor is None or not cursor.isascii() or not cursor.isdecimal():
                        raise ValueError
                    cursor = int(cursor)
                    if not 0 <= cursor <= 9_007_199_254_740_991:
                        raise ValueError
                    browser_sessions.public_output.ensure(thread_id)
            except (CoordinationError, ValueError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Choose one available Codex or Claude conversation and a valid cursor."})
                return
            if not stream:
                self._json(HTTPStatus.OK, result)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            try:
                self.wfile.write(b"retry: 1500\n\n")
                self.wfile.flush()
                while not browser_sessions.closed and self._authorized():
                    records = browser_sessions.public_output.events_after(thread_id, cursor)
                    if browser_sessions.closed or not self._authorized():
                        return
                    for record in records:
                        cursor = record["cursor"]
                        self._write_event(record, cursor)
                        if record["type"] == "reset":
                            self.wfile.flush()
                            return
                    if not records:
                        self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
            except (OSError, ValueError, CoordinationError, sqlite3.OperationalError):
                self.close_connection = True

        def _gzip_selected(self, content_type: str, length: int) -> bool:
            return (length >= _COMPRESSIBLE_BYTES and content_type.startswith("application/json")
                    and getattr(self, "headers", None) is not None and self._remote_request()
                    and accepts_gzip(self.headers.get("Accept-Encoding", "")))

        def _selected_entity_tag(self, tag: str, length: int) -> str:
            """The validator of the JSON coding this request would receive."""
            return gzip_entity_tag(tag) if self._gzip_selected("application/json", length) else tag

        def _conversation_images(self, payload: dict, thread_id: str) -> dict:
            """Address attached images by route for clients that render image references.

            Earlier clients render only inline data URLs, so they keep receiving them.
            """
            if self.headers.get("X-Agent-Coord-Image-References") != "1":
                return payload
            # A provider-backed history without a local transcript cannot serve
            # an older turn's image on demand, so it stays inline.
            if not (store.transcripts.has_thread(thread_id) or store.threads.is_browser_session(thread_id)):
                return payload
            from .conversation_images import externalize_detail, externalize_turn
            if "turn" in payload and "thread" not in payload:
                return {**payload, "turn": externalize_turn(payload["turn"], thread_id)}
            return externalize_detail(payload, thread_id)

        def _json(self, status: HTTPStatus, payload: Any, *, error: BaseException | None = None) -> None:
            recorded = (int(status) >= 400 and isinstance(payload, dict)
                        and self._record_alert(status, payload.get("error"), error))
            self._send(status, "application/json; charset=utf-8", json.dumps(payload).encode(), alert_recorded=recorded)

        def _record_alert(self, status: HTTPStatus, message: Any, error: BaseException | None = None) -> bool:
            """Keep an error the interface is about to show. Never raises."""
            try:
                path = urlparse(getattr(self, "path", "")).path
                # Pairing and change-token gates are refusals, not failures; other
                # agents' external work requests are not interface alerts.
                if (int(status) in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN)
                        or not (path.startswith("/api/browser/") or path == "/api/snapshot")
                        or path == "/api/browser/diagnostics/errors" or self._external_work_path(path)):
                    return False
                return error_alerts.report(
                    source="server_api", route=path, http_method=getattr(self, "command", None), http_status=int(status),
                    error_class=type(error).__name__ if error is not None else f"HTTP{int(status)}",
                    message=message if isinstance(message, str) and message else HTTPStatus(int(status)).phrase)
            except Exception:  # noqa: BLE001 -- recording must never break the response.
                return False

        def _database_busy(self, error: sqlite3.OperationalError) -> None:
            if "locked" not in str(error).lower() and "busy" not in str(error).lower():
                raise error
            # A mutation may have committed before its result was read. Never
            # replay it here or describe an unknown delivery as a failed send.
            message = "Ribbon Field is busy. " + (
                "Check the conversation before sending again." if self.command == "POST"
                else "Try again shortly.")
            self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": message}, error=error)

        def _valid_host(self) -> bool:
            return self._local_request() or self._remote_request()

        def _remote_request(self) -> bool:
            return bool(remote_access and remote_access.origin
                        and self.headers.get("Host") == remote_access.origin.removeprefix("https://"))

        def _authorized(self) -> bool:
            return self._local_request() or bool(self._remote_request()
                and remote_access.authenticated(self.headers.get("Cookie", "")))

        def _local_request(self) -> bool:
            # A proxy request must never inherit localhost's administrative privileges.
            if any(name.lower().startswith(("forwarded", "x-forwarded-", "tailscale-")) for name in self.headers):
                return False
            host = self.headers.get("Host", "")
            port = self.server.server_address[1]
            bound = str(self.server.server_address[0])
            names = {"127.0.0.1", "localhost", "[::1]", f"[{bound}]" if ":" in bound else bound}
            return host in {f"{name}:{port}" for name in names} or (port == 80 and host in names)

        def _check_thread_workspace(self, thread_id):
            # Sidebar panels need the saved workspace boundary. Building a
            # live thread card here waits on unrelated provider checkpoints.
            require_thread_workspaces(
                store,
                [thread_id],
                browser_sessions.cwd,
                extra_workspaces=getattr(browser_sessions, "extra_workspaces", ()),
            )

        def _browser_get(self, parsed) -> None:
            route = parsed.path.removeprefix("/api/browser/")
            query = parse_qs(parsed.query, keep_blank_values=True)
            if route == "config":
                # The page fetches its conversation snapshots after config.
                # Subscribe from here to cover events arriving during startup.
                with browser_sessions.changed:
                    event_cursor = browser_sessions.sequence
                self._json(HTTPStatus.OK, {"token": csrf_token, "cwd": browser_sessions.cwd or os.getcwd(), "workspaceRoot": browser_sessions.cwd,
                                          "recurringSchedules": True,
                                          # Recurrences accept days_of_week and active_hours.
                                          "scheduleWindows": True,
                                          # The asks view checks this before offering kinds, notes, snooze and the log.
                                          "askKinds": True,
                                          "devicePauseReceipts": True,
                                          "threadInstructions": 1,
                                          "askReopen": True,
                                          # Records the user's reply to an open ask, for the mark every device shows.
                                          "askReplies": True,
                                          # Asks carry owner_session_id, and a reply with owner_session_id and
                                          # requestId reaches only the conversation that owns the ask.
                                          "askOwners": True,
                                          "remote": self._remote_request(),
                                          "eventCursor": event_cursor,
                                          "frontendAssetVersion": _workspace_document(_WEB_ROOT)[1],
                                          "conversationSnapshotControls": True,
                                          "compositeOpen": True,
                                          "ordinaryTransferReceipts": bool(getattr(self.server, "transfer_receiver", None)),
                                          "completionCursor": store.threads.completion_cursor(),
                                          "notificationPreferences": notification_policy.preferences(store),
                                          # Settings shows the Antigravity compaction control only when present.
                                          "antigravityCompaction": antigravity_compaction_settings.settings(store)})
            elif route == "performance":
                from .database_writer import performance_snapshot
                self._json(HTTPStatus.OK, performance_snapshot(browser_sessions))
            elif route == "diagnostics/errors":
                severity = query.get("severity", ["all"])[0]
                limit = query.get("limit", ["50"])[0]
                if not limit.isdigit():
                    raise CoordinationError("Limit must be a whole number.")
                error_alerts.flush(timeout=1)
                self._json(HTTPStatus.OK, list_alerts(
                    store, untriaged=query.get("untriaged", ["0"])[0] in {"1", "true"}, severity=severity, limit=int(limit)))
            elif route == "workspace-projects":
                self._json(HTTPStatus.OK, {"data": store.threads.workspace_projects.list()})
            elif route == "desktop-projects":
                self._json(HTTPStatus.OK, browser_sessions.desktop_projects())
            elif route == "html-preview" or route.startswith("html-preview-content/"):
                from .html_preview import read_html
                content = route.startswith("html-preview-content/")
                if content:
                    parts = route.split("/")
                    if len(parts) != 3:
                        raise CoordinationError("Choose a conversation and HTML file to preview.")
                    thread_id, file_path = map(unquote, parts[1:])
                else:
                    if set(query) != {"thread", "path"} or any(len(value) != 1 for value in query.values()):
                        raise CoordinationError("Choose a conversation and HTML file to preview.")
                    thread_id, file_path = query["thread"][0], query["path"][0]
                # Read saved metadata only. Opening output must not resume an agent.
                thread = store.threads.get(thread_id, history=False)
                if not thread_in_workspace(
                    store,
                    thread_id,
                    getattr(browser_sessions, "cwd", None),
                    cwd=thread["cwd"],
                    project_cwd=thread.get("project_cwd"),
                    extra_workspaces=getattr(browser_sessions, "extra_workspaces", ()),
                ):
                    raise CoordinationError("Work thread not found in this workspace.")
                result = read_html(thread["cwd"], file_path)
                if content:
                    self._send(HTTPStatus.OK, "text/html; charset=utf-8", result["html"].encode("utf-8"))
                else:
                    self._json(HTTPStatus.OK, {"name": result["name"]})
            elif route == "provider-usage":
                self._json(HTTPStatus.OK, provider_limits.snapshot())
            elif route == "coordination-metrics":
                if set(query) - {"days"} or any(len(value) != 1 for value in query.values()) or query.get("days", ["30"])[0] not in {"7", "30", "90"}:
                    raise CoordinationError("Choose a 7, 30, or 90 day coordination period.")
                self._json(HTTPStatus.OK, coordination_metrics.snapshot(int(query.get("days", ["30"])[0])))
            elif route == "workspaces":
                self._json(HTTPStatus.OK, {"data": browser_sessions.list_workspaces()})
            elif route in {"activity", "activity/settings", "activity/history"}:
                from .activity_api import query_arguments, read_activity_history
                if any(len(value) != 1 for value in query.values()):
                    raise CoordinationError("Activity query fields must occur once.")
                fields = {key: value[0] for key, value in query.items()}
                if route == "activity/settings":
                    if fields:
                        raise CoordinationError("Activity settings do not accept query fields.")
                    result = browser_sessions.activity.settings()
                elif route == "activity/history":
                    if set(fields) - {"thread_id", "start", "end", "limit", "cursor"}:
                        raise CoordinationError("Choose a thread, optional history period, limit, and cursor.")
                    result = read_activity_history(
                        store,
                        fields.pop("thread_id", None),
                        allowed_cwd=browser_sessions.cwd,
                        extra_workspaces=getattr(browser_sessions, "extra_workspaces", ()),
                        **fields,
                    )
                else:
                    # Preserve the dashboard's interaction rows even while an
                    # older interface remains attached during a runtime update.
                    fields.setdefault("include_turns", False)
                    result = browser_sessions.activity.query(allowed_cwd=browser_sessions.cwd, **query_arguments(fields))
                self._json(HTTPStatus.OK, result)
            elif route == "workspaces/scratchpad":
                directory = resolve_workspace(
                    query.get("path", [None])[0],
                    workspace=browser_sessions.cwd,
                    extra_workspaces=getattr(browser_sessions, "extra_workspaces", ()),
                )
                self._json(HTTPStatus.OK, store.threads.project_scratchpad(directory))
            elif route == "antigravity/compaction":
                self._json(HTTPStatus.OK, antigravity_compaction_settings.settings(store))
            elif route == "speech/settings":
                self._json(HTTPStatus.OK, speech.settings())
            elif route == "jev/settings":
                if not self._local_request():
                    self._json(HTTPStatus.FORBIDDEN, {"error": "Manage Jev in Settings on your Mac."})
                else:
                    self._json(HTTPStatus.OK, jev.settings())
            elif route == "launch-metrics":
                if not self._local_request():
                    self._json(HTTPStatus.FORBIDDEN, {"error": "Use Settings on your Mac."})
                else:
                    self._json(HTTPStatus.OK, launch_metrics.settings(store))
            elif route == "speech/voices":
                self._json(HTTPStatus.OK, {"voices": speech.voices()})
            elif route == "schedules":
                schedules_rev, schedules_data = browser_sessions.schedules.list_with_revision()
                self._json(HTTPStatus.OK, {"data": schedules_data, "revision": schedules_rev})
            elif route == "organization":
                self._json(HTTPStatus.OK, browser_sessions.store.threads.organization.list())
            elif route == "asks":
                from .asks import timestamp
                status = query.get("status", ["open"])[-1] or "open"
                if status not in {"open", "resolved", "withdrawn", "all"}:
                    raise CoordinationError("Ask status must be open, resolved, withdrawn, or all.")
                since = timestamp(query.get("since", [None])[-1] or None, "Since")
                self._json(HTTPStatus.OK, {"data": store.asks.overview(status=status, since=since)})
            elif route.startswith("asks/") and len(route.split("/")) == 2:
                try:
                    ask_id = int(route.split("/")[1])
                except ValueError as error:
                    raise CoordinationError("Ask ID must be a positive integer.") from error
                self._json(HTTPStatus.OK, store.asks.show(ask_id))
            elif route.startswith("projects/") and len(route.split("/")) == 2:
                self._json(HTTPStatus.OK, browser_sessions.store.threads.organization.get_project(unquote(route[9:])))
            elif route == "views":
                self._json(HTTPStatus.OK, {"data": views.list()})
            elif route == "permission-modes":
                yolo = query.get("yolo", ["false"])[0]
                if yolo not in {"true", "false"}:
                    raise CoordinationError("YOLO must be true or false.")
                self._json(HTTPStatus.OK, browser_sessions.permission_selection(
                    query.get("client", ["codex"])[0], cwd=query.get("cwd", [None])[0],
                    yolo=yolo == "true", permission_mode=query.get("permission_mode", [None])[0]))
            elif route == "models":
                self._json(HTTPStatus.OK, {"data": browser_sessions.models(query.get("client", ["codex"])[0])})
            elif route == "sessions":
                self._json(HTTPStatus.OK, {"data": browser_sessions.list_sessions(archived=query.get("archived") == ["true"])})
            elif route == "threads":
                with store.reading():
                    body, tag = browser_sessions.work_thread_inventory_response(archived=query.get("archived") == ["true"])
                # A window that already holds this list skips the transfer and
                # its own parse and render.
                selected = self._selected_entity_tag(tag, len(body))
                if entity_tag_matches(self.headers.get("If-None-Match"), selected):
                    self._send(HTTPStatus.NOT_MODIFIED, "application/json; charset=utf-8", b"", entity_tag=selected)
                else:
                    self._send(HTTPStatus.OK, "application/json; charset=utf-8", body, entity_tag=tag)
            elif route == "roles" and "client" in query:
                # Thread instruction catalog for New Session: provider support,
                # discovered primary agents and folder rule files.
                self._json(HTTPStatus.OK, browser_sessions.instruction_roles(
                    query.get("client", ["codex"])[-1], query.get("cwd", [None])[-1]))
            elif route == "roles":
                from .workspace_roles import list_roles
                self._json(HTTPStatus.OK, list_roles(store, browser_sessions.cwd))
            elif route == "stops":
                self._json(HTTPStatus.OK, browser_sessions.inbox_wake.stopped_conversations())
            elif route == "search":
                from .thread_search import search_browser_threads
                # Reuse the app inventory boundary (workspace and managed-worker
                # exclusions) from one query, without projecting every thread.
                # No detail reads, provider resumes, or seen marks.
                self._json(HTTPStatus.OK, search_browser_threads(store, browser_sessions, query))
            elif route == "threads/metadata":
                from .observer_queries import metadata
                self._json(HTTPStatus.OK, metadata(store, query.get("id", []), allowed_cwd=browser_sessions.cwd))
            elif route.startswith("threads/") and route.endswith("/close-when-done"):
                from .thread_control import ThreadControl
                thread_id = unquote(route[8:-16])
                self._check_thread_workspace(thread_id)
                with store.reading():
                    close_status = ThreadControl(store).status(thread_id)
                self._json(HTTPStatus.OK, close_status)
            elif route.startswith("threads/") and route.endswith("/agent-tree"):
                from .agent_tree import agent_tree
                self._json(HTTPStatus.OK, agent_tree(browser_sessions, unquote(route[8:-11])))
            elif route.startswith("threads/") and route.endswith("/close-plan"):
                from .subagent_close import close_plan
                self._json(HTTPStatus.OK, close_plan(browser_sessions, unquote(route[8:-11])))
            elif route.startswith("threads/") and route.endswith("/scratchpad"):
                thread_id = unquote(route[8:-11])
                self._check_thread_workspace(thread_id)
                with store.reading():
                    scratchpad = store.threads.scratchpad(thread_id)
                self._json(HTTPStatus.OK, scratchpad)
            elif route.startswith("threads/") and route.endswith("/sidecars"):
                thread_id = unquote(route[8:-9])
                self._check_thread_workspace(thread_id)
                from .app_control import AppControl
                control = AppControl(store)
                pending = control.sidecar_request_ids(thread_id)
                with store.reading():
                    watches = browser_sessions.sidecars.watches.list(thread_id)
                self._json(HTTPStatus.OK, {"watches": watches,
                                         "requests": [control.status(key) for key in pending]})
            elif route.startswith("threads/") and route.endswith("/preview"):
                self._json(HTTPStatus.OK, thread_preview(browser_sessions, unquote(route[8:-8])))
            elif route.startswith("threads/") and route.endswith("/messages"):
                thread_id = unquote(route[8:-9])
                self._check_thread_workspace(thread_id)
                session = store.get_session(thread_id)
                self._json(HTTPStatus.OK, {"data": browser_sessions._message_timeline(thread_id, session["cwd"])})
            elif route.startswith("threads/"):
                from .thread_control import ThreadControl
                thread_id = unquote(route[8:])
                with store.reading():
                    thread = browser_sessions.work_thread(thread_id)
                    thread["close_when_done"] = ThreadControl(store).status(thread_id)
                self._json(HTTPStatus.OK, thread)
            elif route.startswith("conversations/") and "/images/" in route:
                # Conversation reads address attached images by digest; the
                # bytes come from the same lossless turn, never a second copy.
                from .conversation_images import resolve_image, valid_digest
                parts = route.split("/")
                if (len(parts) != 6 or parts[0] != "conversations" or parts[2] != "turns" or parts[4] != "images"
                        or not unquote(parts[1]).strip() or not unquote(parts[3]).strip()):
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                thread_id, turn_id, digest = unquote(parts[1]), unquote(parts[3]), parts[5]
                if not valid_digest(digest):
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return

                # A running turn may exist only in live provider state.
                def read_conversation(identifier):
                    with store.reading():
                        return browser_sessions.open_conversation(identifier, recent=True)

                with store.reading():
                    found = resolve_image(thread_id, turn_id, digest, browser_sessions.read_turn_full, read_conversation)
                tag = '"' + digest + '"'
                # A remote device revalidates every reuse, so revoking its pairing
                # also ends access to images it already holds.
                policy = "private, no-cache" if self._remote_request() else "private, max-age=31536000, immutable"
                if found is None:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "Image not found."})
                elif entity_tag_matches(self.headers.get("If-None-Match"), tag):
                    self._send(HTTPStatus.NOT_MODIFIED, found[0], b"", entity_tag=tag, cache_control=policy)
                else:
                    self._send(HTTPStatus.OK, found[0], found[1], entity_tag=tag, cache_control=policy)
            elif route.startswith("conversations/") and route.endswith("/checkpoints"):
                # The complete checkpoint history of a conversation; a recent
                # open carries only the latest checkpoint and the count.
                parts = route.split("/")
                if (len(parts) != 3 or parts[0] != "conversations" or parts[2] != "checkpoints"
                        or not unquote(parts[1]).strip()):
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                thread_id = unquote(parts[1])
                self._check_thread_workspace(thread_id)
                with store.reading():
                    history = store.threads.checkpoint_history(thread_id)
                self._json(HTTPStatus.OK, {"data": history, "count": len(history)})
            elif route.startswith("conversations/") and route.endswith("/open"):
                parts = route.split("/")
                if len(parts) != 3 or parts[0] != "conversations" or parts[2] != "open" or not unquote(parts[1]).strip():
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                thread_id = unquote(parts[1])
                if set(query) - {"view", "full", "before_seq", "limit"} or any(len(v) != 1 for v in query.values()):
                    raise CoordinationError("Conversation open accepts optional view, full, before_seq, and limit parameters.")
                is_full = False
                if "full" in query:
                    if query["full"][0] not in {"0", "1", "false", "true"}:
                        raise CoordinationError("full must be 0, 1, false, or true.")
                    is_full = query["full"][0] in {"1", "true"}
                view = query.get("view", [self.headers.get("X-Agent-Coord-History-View", "recent")])[0]
                if view not in {"complete", "recent"}:
                    raise CoordinationError("History view must be complete or recent.")
                if is_full:
                    view = "complete"
                before_seq = None
                if "before_seq" in query:
                    try:
                        before_seq = int(query["before_seq"][0])
                        if before_seq < 0:
                            raise ValueError
                    except ValueError as exc:
                        raise CoordinationError("before_seq must be a nonnegative integer.") from exc
                from .history_window import RECENT_TURNS
                limit = RECENT_TURNS
                if "limit" in query:
                    try:
                        limit = int(query["limit"][0])
                        if not 1 <= limit <= 200:
                            raise ValueError
                    except ValueError as exc:
                        raise CoordinationError("History limit must be between 1 and 200.") from exc
                schedules_revision = (self.headers.get("X-Agent-Coord-Schedules-Revision") or "").strip() or None
                # Focus, visibility and stream reconnects revalidate the open
                # conversation. An unchanged one costs no transfer, parse or render,
                # and for a settled recent view not even a build: the validator
                # compares a stamp of every input against the one it recorded
                # with the entity tag of the last payload it built.
                conditional = self.headers.get("If-None-Match")
                validator = getattr(browser_sessions, "open_validator", None)
                stamped = validator is not None and view == "recent" and before_seq is None
                variant = (limit, self.headers.get("X-Agent-Coord-Image-References") == "1", schedules_revision or "")
                witness = None
                if stamped:
                    with store.reading():
                        witness = validator.witness(thread_id)
                    recorded = (validator.matches(thread_id, variant, witness.digest)
                                if conditional and witness is not None else None)
                    if recorded is not None:
                        selected = self._selected_entity_tag(recorded[0], recorded[1])
                        if entity_tag_matches(conditional, selected):
                            self._send(HTTPStatus.NOT_MODIFIED, "application/json; charset=utf-8", b"",
                                       entity_tag=selected)
                            return
                with store.reading():
                    result = browser_sessions.open_conversation(
                        thread_id,
                        recent=view == "recent" or before_seq is not None,
                        before_seq=before_seq,
                        limit=limit,
                        schedules_revision=schedules_revision,
                    )
                from .inventory_projection import entity_tag
                body = json.dumps(self._conversation_images(result, thread_id)).encode()
                tag = entity_tag(body)
                if witness is not None and validator.unchanged(witness, thread_id):
                    # Record the pairing only when nothing the build reads
                    # could have changed while it ran; a reverted toggle never
                    # pairs a stale body with the current stamp.
                    validator.remember(thread_id, variant, witness.digest, tag, len(body))
                selected = self._selected_entity_tag(tag, len(body))
                if entity_tag_matches(conditional, selected):
                    self._send(HTTPStatus.NOT_MODIFIED, "application/json; charset=utf-8", b"", entity_tag=selected)
                else:
                    self._send(HTTPStatus.OK, "application/json; charset=utf-8", body, entity_tag=tag)
            elif "public-output" in route.split("/"):
                self._public_output(route, query)
            elif route.startswith("sessions/") and route.endswith("/output") and "/items/" in route:
                # A complete command output, streamed from its file in bounded chunks.
                parts = route.split("/")
                if (len(parts) != 7 or parts[0] != "sessions" or parts[2] != "turns" or parts[4] != "items"
                        or parts[6] != "output"):
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                if set(query) - {"offset", "length"} or any(len(v) != 1 for v in query.values()):
                    raise CoordinationError("Command output accepts optional offset and length parameters.")
                try:
                    offset = int(query.get("offset", ["0"])[0])
                    length = int(query["length"][0]) if "length" in query else None
                except ValueError as exc:
                    raise CoordinationError("Command output offset and length must be integers.") from exc
                if offset < 0 or (length is not None and length < 0):
                    raise CoordinationError("Command output offset and length must not be negative.")
                handle = browser_sessions.open_output(unquote(parts[1]), unquote(parts[3]), unquote(parts[5]))
                if handle is None:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "The complete output is not stored."})
                else:
                    self._send_output_file(handle, offset, length)
            elif route.startswith("sessions/") and route.endswith("/full") and "/turns/" in route:
                parts = route.split("/")
                if len(parts) != 5 or parts[0] != "sessions" or parts[2] != "turns" or parts[4] != "full":
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                thread_id, turn_id = unquote(parts[1]), unquote(parts[3])
                with store.reading():
                    turn = browser_sessions.read_turn_full(thread_id, turn_id)
                if turn is None:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "Turn not found."})
                else:
                    self._json(HTTPStatus.OK, self._conversation_images({"turn": turn}, thread_id))
            elif route.startswith("sessions/"):
                # Opening a conversation asks for its recent view; upward pagination
                # supplies before_seq and optional limit.
                view = self.headers.get("X-Agent-Coord-History-View", "complete")
                if view not in {"complete", "recent"}:
                    raise CoordinationError("History view must be complete or recent.")
                if set(query) - {"before_seq", "limit"} or any(len(v) != 1 for v in query.values()):
                    raise CoordinationError("Session history accepts optional before_seq and limit parameters.")
                before_seq = None
                if "before_seq" in query:
                    try:
                        before_seq = int(query["before_seq"][0])
                        if before_seq < 0:
                            raise ValueError
                    except ValueError as exc:
                        raise CoordinationError("before_seq must be a nonnegative integer.") from exc
                from .history_window import RECENT_TURNS
                limit = RECENT_TURNS
                if "limit" in query:
                    try:
                        limit = int(query["limit"][0])
                        if not 1 <= limit <= 200:
                            raise ValueError
                    except ValueError as exc:
                        raise CoordinationError("History limit must be between 1 and 200.") from exc
                with store.reading():
                    result = browser_sessions.read(
                        unquote(route[9:]),
                        recent=view == "recent" or before_seq is not None,
                        snapshot=True,
                        before_seq=before_seq,
                        limit=limit,
                    )
                    if self.headers.get("X-Agent-Coord-Thread-Controls") == "1":
                        from .thread_control import ThreadControl
                        work = result["work_thread"]
                        work["close_when_done"] = ThreadControl(store).status(work["thread_id"])
                    session_record = result.get("session") or {}
                    if session_record.get("instruction_binding"):
                        # Read-only inspection of the pinned text on single-thread reads only.
                        from . import instruction_bindings
                        session_record["instruction_binding"] = instruction_bindings.detail(
                            store, session_record["thread_id"])
                self._json(HTTPStatus.OK, self._conversation_images(result, unquote(route[9:])))
            elif route == "events":
                try:
                    cursor = (self.headers.get("Last-Event-ID") or query.get("after", ["0"])[0]).split(":")
                    if len(cursor) not in {1, 2}:
                        raise ValueError("Invalid cursor components.")
                    sequence = int(cursor[0])
                    completion_sequence = int(cursor[1] if len(cursor) == 2 else
                                              query.get("completion_after", [store.threads.completion_cursor()])[0])
                    if not all(0 <= value <= 9_223_372_036_854_775_807 for value in (sequence, completion_sequence)):
                        raise ValueError("Cursor out of range.")
                except ValueError as exc:
                    raise CoordinationError("Invalid event cursor.") from exc
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                try:
                    self.wfile.write(b"retry: 1500\n\n")
                    self.wfile.flush()
                    self._stream_events(sequence, completion_sequence, query.get("images") == ["references"])
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                        raise
                    # Headers are already sent. Let EventSource reconnect;
                    # never append an HTTP error response inside the stream.
                    self.close_connection = True
                except (OSError, ValueError):
                    self.close_connection = True
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        @staticmethod
        def _external_work_path(path):
            return path == external_work_control.ROUTE or path.startswith(external_work_control.ROUTE + "/")

        def _external_work(self):
            try:
                external_work_control.handle_http(self, self.server.external_work)
            except sqlite3.OperationalError as exc:
                self._database_busy(exc)

        def _integration_authorized(self):
            if (not self._local_request() or not csrf_token
                    or not secrets.compare_digest(self.headers.get("X-Agent-Coord-Token", "").encode("latin1"), csrf_token.encode())
                    or self.headers.get("Origin") not in (None, "http://" + self.headers.get("Host", ""))
                    or self.headers.get("Sec-Fetch-Site") == "cross-site"):
                self._json(HTTPStatus.FORBIDDEN, {"error": "Manage integrations from an authenticated local Ribbon Field session."})
                return False
            return True

        def _integration_response(self, settings=None):
            connector = self.server.stoic_integration
            if connector is None:
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "The Stoic integration is unavailable."})
                return
            self._json(HTTPStatus.OK, connector.status() if settings is None else connector.configure(settings))

        def do_PATCH(self) -> None:
            if urlparse(self.path).path != "/api/browser/integrations/stoic":
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            if self._integration_authorized():
                self.do_POST()

        def do_POST(self) -> None:
            self._start_metrics("POST")
            with browser_sessions.admission.enter() as admitted:
                if not admitted:
                    self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": browser_sessions.admission.message(
                        "Runtime maintenance is pausing new work. Try again shortly.")})
                    return
                try:
                    # Browser and paired-device changes act for the user; external
                    # work requests come from other agents.
                    path = urlparse(self.path).path
                    from .activity_api import client_device_scope
                    external = self._external_work_path(path)
                    # Only a browser request names the device a person acted from.
                    with change_origin(*(("agent", "external_work") if external else ("human", "app"))), \
                            client_device_scope({} if external else self.headers):
                        self._admitted_POST()
                finally:
                    # Recording a visit or refreshing metrics leaves every thread card intact.
                    if urlparse(self.path).path not in {"/api/browser/activity/events",
                                                        "/api/browser/diagnostics/errors",
                                                        "/api/browser/diagnostics/device-pauses",
                                                        "/api/browser/provider-usage/refresh",
                                                        "/api/browser/coordination-metrics/refresh"}:
                        browser_sessions.inventory_changed()

        def _admitted_POST(self) -> None:
            path = urlparse(self.path).path
            if self._external_work_path(path):
                self._external_work()
                return
            origin = self.headers.get("Origin")
            pairing = path == "/api/remote/pair" and self._remote_request()
            expected_origin = remote_access.origin if self._remote_request() else "http://" + self.headers.get("Host", "")
            if (not self._valid_host() or not csrf_token or
                (not pairing and not secrets.compare_digest(self.headers.get("X-Agent-Coord-Token", ""), csrf_token)) or
                (origin is not None and origin != expected_origin) or
                (self._remote_request() and origin != expected_origin) or
                self.headers.get("Sec-Fetch-Site") == "cross-site"):
                self._json(HTTPStatus.FORBIDDEN, {"error": "Reload Ribbon Field before making changes."})
                return
            if not pairing and not self._authorized():
                self._json(HTTPStatus.UNAUTHORIZED, {"error": "Pair this device using a fresh link from your Mac."})
                return
            if path.startswith("/api/remote/") and not pairing and not self._local_request():
                self._json(HTTPStatus.FORBIDDEN, {"error": "Manage remote access on your Mac."})
                return
            if browser_sessions is None:
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Browser sessions unavailable."})
                return
            if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
                self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Send a JSON request."})
                return
            try:
                route = urlparse(self.path).path.split("/")[1:]
                image_route = len(route) == 5 and route[:3] == ["api", "browser", "sessions"] and route[4] in {"messages", "queue"}
                schedule_route = route[:3] == ["api", "browser", "schedules"]
                max_body = MAX_MESSAGE_BODY_BYTES if image_route else 1024 * 1024 if schedule_route else _MAX_BODY_BYTES
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= max_body:
                    self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Request body is empty or too large."})
                    return
                self.connection.settimeout(10)
                raw_body = self.rfile.read(length)
                self._body_read = True
                if len(raw_body) < length:
                    # A page closing during a keepalive upload ends the body
                    # early. Its request is incomplete, not a server defect.
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "Request body is incomplete."})
                    return
                body = json.loads(raw_body)
                if not isinstance(body, dict):
                    raise ValueError("Expected a JSON object.")
                if route == ["api", "browser", "integrations", "stoic"] and self.command == "PATCH":
                    self._integration_response(body)
                    return
                if route == ["api", "browser", "diagnostics", "device-pauses"]:
                    # A receipt has no target parameter or return path to the UI.
                    device = remote_access.device_id(self.headers.get("Cookie", "")) if self._remote_request() else "local"
                    if not device:
                        self._json(HTTPStatus.FORBIDDEN, {"error": "Pair this device first."})
                        return
                    remote_access.pauses.record(device, body, remote_access.clock())
                    self._json(HTTPStatus.ACCEPTED, {"recorded": True})
                    return
                if route == ["api", "browser", "diagnostics", "errors"]:
                    self._json(HTTPStatus.ACCEPTED, report_client_alert(error_alerts, body))
                    return
                if route[:3] == ["api", "browser", "activity"]:
                    from .activity_api import record_browser_events, create_activity_review
                    if route == ["api", "browser", "activity", "events"]:
                        result = record_browser_events(browser_sessions, body)
                    elif route == ["api", "browser", "activity", "review"]:
                        result = create_activity_review(browser_sessions, body)
                    elif route == ["api", "browser", "activity", "settings"]:
                        if set(body) != {"enabled"} or type(body["enabled"]) is not bool:
                            raise CoordinationError("Choose enabled: true or false.")
                        result = browser_sessions.activity.configure(body["enabled"])
                    elif route == ["api", "browser", "activity", "clear"]:
                        if set(body) - {"before"}:
                            raise CoordinationError("Clearing activity accepts an optional before timestamp.")
                        result = browser_sessions.activity.clear(**body)
                    else:
                        raise CoordinationError("Unknown activity action.")
                    self._json(HTTPStatus.OK, result)
                    return
                if route[:3] == ["api", "browser", "roles"]:
                    # App requests act for the user, who may appoint any holder.
                    from . import workspace_roles
                    if len(route) == 3:
                        if set(body) != {"name"}:
                            raise CoordinationError("Creating a role accepts a name only.")
                        result = workspace_roles.create_role(store, workspace=browser_sessions.cwd, name=body["name"],
                                                             requester_kind="user")
                    elif len(route) == 5 and route[4] == "holder":
                        if set(body) != {"session_id"} or not (body["session_id"] is None or isinstance(body["session_id"], str)):
                            raise CoordinationError("Choose a holder session_id, or null to vacate the role.")
                        result = workspace_roles.appoint(store, role_id=unquote(route[3]), holder=body["session_id"],
                                                         requester_kind="user", workspace=browser_sessions.cwd)
                    elif len(route) == 5 and route[4] == "delete" and not body:
                        result = workspace_roles.delete_role(store, role_id=unquote(route[3]), workspace=browser_sessions.cwd)
                    else:
                        raise CoordinationError("Unknown role action.")
                    browser_sessions._publish("browser/changed", {})
                    self._json(HTTPStatus.OK, result)
                    return
                if route == ["api", "browser", "stops", "release"]:
                    if set(body) != {"thread_ids"}:
                        raise CoordinationError("Releasing Stops accepts thread_ids only.")
                    result = browser_sessions.inbox_wake.release_stops(body["thread_ids"])
                    browser_sessions._publish("browser/changed", {})
                    self._json(HTTPStatus.OK, result)
                    return
                if route == ["api", "browser", "provider-usage", "refresh"]:
                    if set(body) != {"provider"}:
                        raise ValueError("Expected a usage provider.")
                    self._json(HTTPStatus.OK, provider_limits.refresh(body["provider"]))
                    return
                if route == ["api", "browser", "coordination-metrics", "refresh"]:
                    if body:
                        raise CoordinationError("Coordination refresh does not accept fields.")
                    self._json(HTTPStatus.ACCEPTED, coordination_metrics.refresh())
                    return
                if route in (["api", "browser", "launch-metrics"], ["api", "browser", "launch-metrics", "attribution"]):
                    if not self._local_request():
                        self._json(HTTPStatus.FORBIDDEN, {"error": "Use Settings on your Mac."})
                    elif route[-1] == "attribution":
                        if set(body) != {"download_token"}:
                            raise ValueError("Expected a download token.")
                        launch_metrics.attribute(store, body["download_token"])
                        self._json(HTTPStatus.OK, {"status": "ok"})
                    else:
                        if set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
                            raise ValueError("Expected an enabled boolean.")
                        self._json(HTTPStatus.OK, launch_metrics.configure(store, body["enabled"]))
                    return
                if route == ["api", "browser", "jev", "settings"]:
                    if not self._local_request():
                        self._json(HTTPStatus.FORBIDDEN, {"error": "Manage Jev in Settings on your Mac."})
                    else:
                        result = jev.configure(body)
                        browser_sessions.classifier.wake()
                        self._json(HTTPStatus.OK, result)
                    return
                if route == ["api", "browser", "speech", "settings"]:
                    if not self._local_request():
                        self._json(HTTPStatus.FORBIDDEN, {"error": "Configure Kokoro in Speech settings on your Mac."})
                    else:
                        self._json(HTTPStatus.OK, speech.configure(body))
                    return
                if route == ["api", "browser", "speech", "audio"]:
                    if body == {"test": True}:
                        text = "Speech is ready. Ribbon Field can read your replies aloud."
                    else:
                        if set(body) != {"thread_id", "turn_id"} or any(
                            not isinstance(value, str) or not 0 < len(value) <= 200 for value in body.values()
                        ):
                            raise CoordinationError("Choose a completed chat reply to read aloud.")
                        detail = browser_sessions.read(body["thread_id"])
                        turn = next((turn for turn in detail["thread"].get("turns", []) if turn.get("id") == body["turn_id"]), None)
                        if turn is None:
                            raise CoordinationError("That reply is no longer available.")
                        text = spoken_text(turn)
                    data = speech.synthesize(text)
                    # Device access may have expired or been revoked during generation.
                    if not self._authorized():
                        self._json(HTTPStatus.UNAUTHORIZED, {"error": "Pair this device again to listen."})
                    else:
                        self._send(HTTPStatus.OK, "audio/mpeg", data)
                    return
                if route == ["api", "browser", "schedules"]:
                    self._json(HTTPStatus.CREATED, browser_sessions.schedules.create(body))
                    return
                if len(route) == 4 and route[:3] == ["api", "browser", "schedules"]:
                    self._json(HTTPStatus.OK, browser_sessions.schedules.change(unquote(route[3]), body))
                    return
                if len(route) == 4 and route[:3] == ["api", "browser", "files"]:
                    self._json(HTTPStatus.OK, workspace_files(route[3], body, browser_sessions.cwd))
                    return
                if route == ["api", "browser", "skills"]:
                    self._json(HTTPStatus.OK, {"data": skill_catalog(browser_sessions, body)})
                    return
                if route == ["api", "browser", "session-defaults"]:
                    self._json(HTTPStatus.OK, session_defaults(browser_sessions, body))
                    return
                if route == ["api", "browser", "desktop-projects"]:
                    if not self._local_request():
                        self._json(HTTPStatus.FORBIDDEN, {"error": "Only the Mac app can publish open projects."})
                        return
                    if set(body) != {"windowId", "projects", "active"}:
                        raise CoordinationError("Desktop project sync requires a window, project paths, and active project.")
                    projects = body["projects"]
                    if (not isinstance(body["windowId"], str) or not isinstance(body["active"], str)
                            or not isinstance(projects, list) or any(not isinstance(path, str) for path in projects)):
                        raise CoordinationError("Desktop projects must be a list of directory paths.")
                    resolved = [resolve_workspace(path, workspace=browser_sessions.cwd) for path in projects]
                    active = resolve_workspace(body["active"], workspace=browser_sessions.cwd) if body["active"] else ""
                    self._json(HTTPStatus.OK, browser_sessions.update_desktop_projects(body["windowId"], resolved, active))
                    return
                if route[:3] == ["api", "browser", "native-push"] and native_push is not None:
                    device = remote_access.device_id(self.headers.get("Cookie", "")) if self._remote_request() else None
                    if device is None:
                        self._json(HTTPStatus.FORBIDDEN, {"error": "Enable notifications on a paired remote device."})
                        return
                    if route == ["api", "browser", "native-push", "subscribe"] and set(body) == {"registration"}:
                        result = native_push.subscribe(device, body["registration"])
                    elif route == ["api", "browser", "native-push", "unsubscribe"] and not body:
                        result = native_push.unsubscribe(device)
                    elif route == ["api", "browser", "native-push", "test"] and not body:
                        result = native_push.test(device)
                    else:
                        raise CoordinationError("Unknown native notification action or invalid fields.")
                    self._json(HTTPStatus.OK, result)
                    return
                if route[:3] == ["api", "browser", "push"] and web_push is not None:
                    device = remote_access.device_id(self.headers.get("Cookie", "")) if self._remote_request() else None
                    if device is None:
                        self._json(HTTPStatus.FORBIDDEN, {"error": "Enable phone notifications on a paired remote device."})
                        return
                    if route == ["api", "browser", "push", "subscribe"] and set(body) == {"subscription"}:
                        result = web_push.subscribe(device, body["subscription"])
                    elif route == ["api", "browser", "push", "unsubscribe"] and not body:
                        result = web_push.unsubscribe(device)
                    elif route == ["api", "browser", "push", "test"] and not body:
                        result = web_push.test(device)
                    else:
                        raise CoordinationError("Unknown phone notification action or invalid fields.")
                    self._json(HTTPStatus.OK, result)
                    return
                if route[:2] == ["api", "remote"] and remote_access is not None:
                    if pairing:
                        if set(body) != {"token", "name"}:
                            raise CoordinationError("Pairing requires a token and device name.")
                        cookie = remote_access.redeem(body["token"], body["name"])
                        self._send(HTTPStatus.OK, "application/json", b'{"paired":true}', cookie=cookie)
                        return
                    if route == ["api", "remote", "enable"] and set(body) <= {"port"}:
                        result = remote_access.enable(body.get("port", 443))
                    elif route == ["api", "remote", "disable"] and not body:
                        result = remote_access.disable()
                    elif route == ["api", "remote", "pairing"] and not body:
                        result = remote_access.pairing()
                    elif route == ["api", "remote", "revoke"] and set(body) == {"id"} and isinstance(body["id"], str):
                        result = remote_access.revoke(body["id"])
                    else:
                        raise CoordinationError("Unknown remote access action or invalid fields.")
                    self._json(HTTPStatus.OK, result)
                    return
                if route[:3] == ["api", "browser", "send-work"]:
                    from . import send_work
                    operation = {"suggest": send_work.suggestions, "send": send_work.submit, "status": send_work.status,
                                 "dispatcher-settings": send_work.dispatcher_settings}.get(route[3] if len(route) == 4 else "")
                    if operation is None:
                        raise CoordinationError("Unknown send-work action.")
                    self._json(HTTPStatus.OK, operation(browser_sessions.dispatch, body))
                    return
                if route == ["api", "browser", "navigation", "resolve"]:
                    if set(body) != {"url"}:
                        raise CoordinationError("Navigation requires an app link.")
                    self._json(HTTPStatus.OK, navigation.resolve(body["url"]))
                    return
                if route == ["api", "browser", "navigation", "ack"]:
                    self._json(HTTPStatus.OK, navigation.acknowledge(body))
                    return
                if route[:3] == ["api", "browser", "views"]:
                    if len(route) == 3:
                        if body.get("cwd") is not None:
                            body["cwd"] = resolve_workspace(
                                body["cwd"],
                                workspace=browser_sessions.cwd,
                                extra_workspaces=getattr(browser_sessions, "extra_workspaces", ()),
                            )
                        self._json(HTTPStatus.CREATED, views.create(body))
                    elif len(route) == 4:
                        self._json(HTTPStatus.OK, views.update(unquote(route[3]), body))
                    elif len(route) == 5 and route[4] in {"delete", "move"}:
                        if route[4] == "delete":
                            views.delete(unquote(route[3]), body)
                        else:
                            views.move(unquote(route[3]), body)
                        self._json(HTTPStatus.OK, {"data": views.list()})
                    else:
                        raise CoordinationError("Unknown view action.")
                    return
                if route == ["api", "browser", "workspaces", "scratchpad"]:
                    if set(body) != {"path", "text"}:
                        raise CoordinationError("Project scratchpad accepts a path and text.")
                    directory = resolve_workspace(
                        body["path"],
                        workspace=browser_sessions.cwd,
                        extra_workspaces=getattr(browser_sessions, "extra_workspaces", ()),
                    )
                    self._json(HTTPStatus.OK, store.threads.project_scratchpad(directory, body["text"]))
                    return
                if route in (["api", "browser", "workspaces", "open"], ["api", "browser", "workspaces", "resolve"]):
                    if set(body) != {"path"}:
                        raise CoordinationError("Opening a folder accepts a path.")
                    directory = resolve_workspace(
                        body["path"],
                        workspace=browser_sessions.cwd,
                        extra_workspaces=getattr(browser_sessions, "extra_workspaces", ()),
                    )
                    if route[-1] == "resolve":
                        self._json(HTTPStatus.OK, {"cwd": directory})
                        return
                    repository = (browser_sessions.store.threads.organization.add_repository(directory)
                                  if repository_root(directory) else None)
                    project = store.threads.workspace_projects.open(directory)
                    browser_sessions._publish("browser/changed", {})
                    self._json(HTTPStatus.OK, {**project, "repository": repository})
                    return
                if route == ["api", "browser", "projects"]:
                    if set(body) - {"name", "cwd"} or "name" not in body:
                        raise CoordinationError("Group creation accepts a name and project directory.")
                    if "cwd" not in body:
                        directory = browser_sessions.cwd or str(Path.cwd())
                        group_cwd = resolve_workspace(
                            directory,
                            workspace=browser_sessions.cwd,
                            extra_workspaces=getattr(browser_sessions, "extra_workspaces", ()),
                        )
                    elif body["cwd"] is None or body["cwd"] == "":
                        group_cwd = None
                    else:
                        group_cwd = resolve_workspace(
                            body["cwd"],
                            workspace=browser_sessions.cwd,
                            extra_workspaces=getattr(browser_sessions, "extra_workspaces", ()),
                        )
                    self._json(HTTPStatus.CREATED, browser_sessions.store.threads.organization.create_project(body["name"], group_cwd))
                    return
                if route[:3] == ["api", "browser", "projects"] and len(route) == 4:
                    if set(body) != {"name"}:
                        raise CoordinationError("Renaming a group accepts a name.")
                    self._json(HTTPStatus.OK, browser_sessions.store.threads.organization.rename_project(unquote(route[3]), body["name"]))
                    return
                if route[:3] == ["api", "browser", "projects"] and len(route) == 5 and route[4] == "delete":
                    if set(body) != {"thread_count"}:
                        raise CoordinationError("Removing a group requires its current conversation count.")
                    self._json(HTTPStatus.OK, browser_sessions.store.threads.organization.delete_project(
                        unquote(route[3]), expected_count=body["thread_count"]))
                    return
                if route == ["api", "browser", "repositories"]:
                    if set(body) != {"path"}:
                        raise CoordinationError("Repository registration accepts a path.")
                    repository = browser_sessions.store.threads.organization.add_repository(body["path"])
                    browser_sessions.allow_workspace(repository["root"])
                    self._json(HTTPStatus.CREATED, repository)
                    return
                if route[:3] == ["api", "browser", "asks"]:
                    if len(route) not in (4, 5) or (len(route) == 5 and route[4] not in {"snooze", "reply", "reopen"}):
                        raise CoordinationError("Choose an ask to resolve.")
                    try:
                        ask_id = int(route[3])
                    except ValueError as exc:
                        raise CoordinationError("Ask ID must be a positive integer.") from exc
                    if len(route) == 5 and route[4] == "reply":
                        if set(body) == {"text", "requestId", "owner_session_id"}:
                            # Deliver to the conversation that owns the ask, checked when the message is accepted.
                            result = store.asks.deliver_reply(ask_id, body["text"], owner_session_id=body["owner_session_id"],
                                                              request_id=body["requestId"], submit=browser_sessions.submit)
                        elif set(body) == {"text"}:
                            result = store.asks.reply(ask_id, body["text"])
                        else:
                            raise CoordinationError("Record a reply to an ask with text, or deliver one with text, requestId "
                                                    "and owner_session_id.")
                    elif len(route) == 5 and route[4] == "reopen":
                        if body:
                            raise CoordinationError("Reopen an ask with an empty object.")
                        result = store.asks.reopen(ask_id)
                    elif len(route) == 5:
                        if set(body) != {"until"}:
                            raise CoordinationError("Snooze an ask with until: a future time, or null to show it again.")
                        result = store.asks.snooze(ask_id, body["until"])
                    elif "resolution" in body:
                        if set(body) - {"resolution", "option", "answer", "note", "values"}:
                            raise CoordinationError("Resolve an ask with resolution and, where they apply, option, answer and note.")
                        result = store.asks.resolve(ask_id, body["resolution"], option=body.get("option"),
                                                    answer=body.get("answer"), note=body.get("note"), values=body.get("values"))
                    else:
                        # Clients written before kinds answer a decision with one of these bodies.
                        if set(body) not in ({"answer"}, {"option"}):
                            raise CoordinationError("Answer an ask with either option or answer text.")
                        result = store.asks.answer(ask_id, answer=body.get("answer"), option=body.get("option"))
                    for thread in dict.fromkeys((result["session_id"], result.get("owner_session_id"))):
                        if thread:
                            browser_sessions._publish("browser/changed", {"threadId": thread})
                    self._json(HTTPStatus.OK, result)
                    return
                if route == ["api", "browser", "antigravity", "compaction"]:
                    # Every paired device shares this one value; the provider reads it live.
                    self._json(HTTPStatus.OK, antigravity_compaction_settings.configure(store, body))
                    return
                if route == ["api", "browser", "notifications", "preferences"]:
                    result = notification_policy.configure_preferences(store, body)
                    browser_sessions._publish("browser/notificationPreferences", result)
                    self._json(HTTPStatus.OK, result)
                    return
                if route == ["api", "browser", "notifications", "claim"]:
                    if set(body) == {"completion_id"}:
                        claimed = browser_sessions.claim_notification(body["completion_id"])
                    elif set(body) == {"request_key"}:
                        claimed = browser_sessions.claim_approval_notification(body["request_key"])
                    elif set(body) == {"snooze_id"}:
                        claimed = browser_sessions.claim_snooze_notification(body["snooze_id"])
                    else:
                        raise CoordinationError("Notification claim requires a completion ID, approval request key, or snooze ID.")
                    self._json(HTTPStatus.OK, {"claimed": claimed})
                    return
                if route[:3] == ["api", "browser", "threads"]:
                    if len(route) not in {4, 5}:
                        raise CoordinationError("Choose a work thread.")
                    thread_id = unquote(route[3])
                    if len(route) == 4:
                        with change_origin("human", "browser_ui"):
                            result = browser_sessions.update_work_thread(
                                thread_id, body, prefer_minimal=self.headers.get("Prefer") == "return=minimal")
                    elif route[4] == "sidecars":
                        browser_sessions.work_thread(thread_id, history=False)
                        from .app_control import AppControl
                        control = AppControl(store)
                        if "action" in body:
                            if set(body) != {"action", "id"}:
                                raise CoordinationError("Sidecar controls require action and id.")
                            watch = browser_sessions.sidecars.watches.get(body["id"])
                            if thread_id != watch["target_id"]:
                                raise CoordinationError("Open the watched conversation to change its sidecar.")
                            result = browser_sessions.sidecars.watches.change(body["id"], body["action"])
                        elif "cancel_request" in body:
                            if set(body) != {"cancel_request"}:
                                raise CoordinationError("Cancel accepts a request ID only.")
                            with store._connection() as db:
                                pending = db.execute("SELECT payload_json FROM app_control_requests WHERE request_id=? AND operation='sidecar'", (body["cancel_request"],)).fetchone()
                            if not pending or json.loads(pending[0])["target_id"] != thread_id:
                                raise CoordinationError("Sidecar request not found for this conversation.")
                            result = control.cancel(body["cancel_request"])
                        else:
                            payload = dict(body)
                            request_id = payload.pop("request_id", None)
                            payload["target_id"] = thread_id
                            result = control.request("sidecar", thread_id, payload, request_id=request_id)
                        browser_sessions._publish("browser/changed", {"threadId": thread_id})
                    elif route[4] == "scratchpad":
                        browser_sessions.work_thread(thread_id, history=False)
                        if set(body) != {"text"}:
                            raise CoordinationError("Scratchpad accepts text only.")
                        result = store.threads.scratchpad(thread_id, body["text"])
                    elif route[4] == "links":
                        result = browser_sessions.link_work_thread(thread_id, body)
                    elif route[4] == "checkpoint":
                        result = browser_sessions.checkpoint_work_thread(thread_id, body)
                    elif route[4] == "resume":
                        result = browser_sessions.resume_work_thread(thread_id)
                    elif route[4] == "resume-inbox":
                        if set(body) != {"expected_message_id"}:
                            raise CoordinationError("Wake recovery requires the inspected message ID.")
                        browser_sessions.work_thread(thread_id, history=False)
                        result = browser_sessions.inbox_wake.recover_wake(thread_id, body["expected_message_id"], None)
                    elif route[4] == "fork":
                        if body:
                            raise CoordinationError("Fork accepts an empty object.")
                        result = browser_sessions.fork_work_thread(thread_id)
                    elif route[4] == "move":
                        from .thread_move import move_work_thread
                        if set(body) != {"cwd"}:
                            raise CoordinationError("Moving a thread accepts its destination cwd only.")
                        result = move_work_thread(browser_sessions, thread_id, body["cwd"])
                    elif route[4] == "close-when-done":
                        from .thread_control import ThreadControl
                        if set(body) != {"enabled"} or not isinstance(body["enabled"], bool):
                            raise CoordinationError("Close when done accepts enabled: true or false.")
                        with browser_sessions._thread_lock(thread_id):
                            thread = browser_sessions.work_thread(thread_id, history=False)
                            if not thread["browser_session"]:
                                raise CoordinationError("Close when done requires an app conversation.")
                            control = ThreadControl(store)
                            result = (control.request_close(thread_id, after_turn=True, success_only=True)
                                      if body["enabled"] else control.cancel(thread_id))
                        browser_sessions._publish("browser/changed", {"threadId": thread_id})
                    elif route[4] == "supervisor":
                        # App requests act for the user, who may give any agent a new supervisor.
                        from .workspace_roles import assign_supervisor
                        if set(body) != {"session_id"} or not isinstance(body["session_id"], str):
                            raise CoordinationError("Choose the supervising session_id.")
                        browser_sessions.work_thread(thread_id, history=False)
                        result = assign_supervisor(store, thread_id=thread_id, holder=body["session_id"],
                                                   workspace=browser_sessions.cwd)
                        browser_sessions._publish("browser/changed", {"threadId": thread_id})
                    elif route[4] == "close":
                        from .subagent_close import close_with_subagents
                        result = close_with_subagents(browser_sessions, thread_id, body)
                    elif route[4] == "reopen":
                        if body:
                            raise CoordinationError("Close and reopen accept an empty object.")
                        result = browser_sessions.reopen_work_thread(thread_id)
                    else:
                        raise CoordinationError("Unknown thread action.")
                    self._json(HTTPStatus.OK, result)
                    return
                if route[:3] != ["api", "browser", "sessions"]:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                if len(route) == 3:
                    self._json(HTTPStatus.CREATED, browser_sessions.create(body))
                    return
                thread_id = unquote(route[3])
                if len(route) == 4:
                    result = browser_sessions.update(thread_id, body)
                elif len(route) == 5 and route[4] == "messages":
                    result = browser_sessions.submit(thread_id, body)
                elif len(route) == 5 and route[4] == "review-failed-turn":
                    result = self._conversation_images(browser_sessions.review_failed_turn(thread_id, body.get("turnId")), thread_id)
                elif len(route) == 5 and route[4] == "queue":
                    result = (browser_sessions.queue.change(thread_id, body) if "action" in body
                              else browser_sessions.submit(thread_id, body, queued=True))
                elif len(route) == 5 and route[4] == "dispatch":
                    browser_sessions._record(thread_id)
                    result = (browser_sessions.dispatch.resolve(thread_id, body) if "action" in body
                              else browser_sessions.dispatch.configure(thread_id, body))
                elif len(route) == 5 and route[4] == "prewarm":
                    if body:
                        raise CoordinationError("Prewarm accepts an empty object.")
                    result = browser_sessions.prewarm(thread_id)
                elif len(route) == 5 and route[4] == "interrupt":
                    from .activity_api import activity_context, record_accepted
                    context = activity_context(body)
                    result = browser_sessions.interrupt(thread_id)
                    record_accepted(store, "decision_submitted", thread_id, context=context, details={"action": "stop"})
                elif len(route) == 5 and route[4] == "review":
                    browser_sessions._record(thread_id)
                    if body != {"action": "cancel"}:
                        raise CoordinationError("Choose cancel to stop review.")
                    result = {"cancelled": browser_sessions.reviews.cancel(thread_id)}
                elif len(route) == 6 and route[4] == "requests":
                    from .activity_api import activity_context, record_accepted
                    context = activity_context(body)
                    result = browser_sessions.answer(thread_id, unquote(route[5]), body)
                    record_accepted(store, "decision_submitted", thread_id, context=context,
                                    event_id="decision:" + unquote(route[5]),
                                    details={"action": "answer", "request_key": unquote(route[5])})
                else:
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                self._json(HTTPStatus.OK, result)
            except SubmissionUncertainError as exc:
                self._json(HTTPStatus.CONFLICT, {"error": str(exc), "code": "submission_uncertain"}, error=exc)
            except AskOwnerChangedError as exc:
                self._json(HTTPStatus.CONFLICT, {"error": str(exc), "code": "ask_owner_changed",
                                                 "owner_session_id": exc.owner_session_id}, error=exc)
            except BrowserBusyError as exc:
                self._json(HTTPStatus.CONFLICT, {"error": str(exc)}, error=exc)
            except FolderUnavailableError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc), "code": "folder_unavailable"}, error=exc)
            except sqlite3.OperationalError as exc:
                self._database_busy(exc)
            except (CoordinationError, ValueError, OSError) as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, error=exc)

        def log_message(self, _format: str, *args: Any) -> None:
            return

    def recording_unhandled(method):
        # A request that ends in an unhandled exception closes its connection, and
        # the interface can report only that the connection failed. Keep the cause.
        @functools.wraps(method)
        def handle(self):
            try:
                return method(self)
            except (ConnectionError, TimeoutError):
                raise  # The client went away; there is no alert to keep.
            except Exception as exc:
                self._record_alert(HTTPStatus.INTERNAL_SERVER_ERROR, str(exc) or type(exc).__name__, exc)
                raise
        return handle

    # PATCH delegates to POST, which records for both.
    for name in ("do_GET", "do_POST"):
        setattr(Handler, name, recording_unhandled(getattr(Handler, name)))
    Handler.error_alerts = error_alerts
    return Handler


class LoopbackHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    max_idle_workers = 8
    browser_sessions: BrowserSessions | None = None
    remote_access: RemoteAccess | None = None
    web_push: WebPush | None = None
    native_push: NativePush | None = None
    thread_control: ThreadControlWorker | None = None
    app_control: AppControlWorker | None = None
    coordination_metrics: CoordinationMetrics | None = None
    notification_broadcaster: _NotificationBroadcaster | None = None

    stoic_integration = None

    def __init__(self, *args, **kwargs):
        self._worker_lock = threading.Lock()
        self._idle_workers = []
        self._workers_closing = False
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        # Reuse a worker's thread-local SQLite handles across short requests.
        # Long-lived event streams never occupy a slot needed by another client.
        with self._worker_lock:
            if self._idle_workers:
                self._idle_workers.pop().put((request, client_address))
                return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        mailbox = queue.SimpleQueue()
        while True:
            super().process_request_thread(request, client_address)
            with self._worker_lock:
                if self._workers_closing or len(self._idle_workers) >= self.max_idle_workers:
                    return
                self._idle_workers.append(mailbox)
            next_request = mailbox.get()
            if next_request is None:
                return
            request, client_address = next_request

    def server_close(self) -> None:
        with self._worker_lock:
            self._workers_closing = True
            for mailbox in self._idle_workers:
                mailbox.put(None)
            self._idle_workers.clear()
        try:
            error_alerts = getattr(self.RequestHandlerClass, "error_alerts", None)
            if error_alerts is not None:
                # Accepted alerts are written before the sessions and store close.
                error_alerts.close()
            if self.notification_broadcaster is not None:
                self.notification_broadcaster.close()
            if self.stoic_integration is not None:
                self.stoic_integration.close()
            if self.coordination_metrics is not None:
                self.coordination_metrics.close()
            if self.app_control is not None:
                self.app_control.close()
            if self.thread_control is not None:
                self.thread_control.close()
            if self.web_push is not None:
                self.web_push.close()
            if self.native_push is not None:
                self.native_push.close()
            if self.remote_access is not None:
                self.remote_access.close()
        finally:
            try:
                if self.browser_sessions is not None:
                    self.browser_sessions.close()
            finally:
                super().server_close()

    def server_bind(self) -> None:
        # HTTPServer performs a reverse-DNS lookup only to populate a cosmetic
        # server_name attribute. That lookup can block on offline machines.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class LoopbackIPv6HTTPServer(LoopbackHTTPServer):
    address_family = socket.AF_INET6


def make_ui_server(
    store: CoordinationStore,
    *,
    host: str = DEFAULT_UI_HOST,
    port: int = DEFAULT_UI_PORT,
    parent_session_id: str | None = None,
    cwd: str | None = None,
    browser_sessions: BrowserSessions | None = None,
    remote_access: RemoteAccess | None = None,
    admission_paused: bool = False,
    retain_transport_on_close: bool = False,
    csrf_token: str | None = None,
) -> ThreadingHTTPServer:
    """``csrf_token`` continues the change token of the server this one replaces."""
    _validate_loopback(host)
    if not 0 <= port <= 65535:
        raise CoordinationError("Ribbon Field UI port must be between 0 and 65535.")
    # This process serves interactive requests alongside Python inventory and
    # provider work. Shorter interpreter timeslices reduce accumulated GIL
    # handoff delays around short SQLite/socket operations. Preserve a caller's
    # already shorter interval; this is not an OS scheduling guarantee.
    sys.setswitchinterval(min(sys.getswitchinterval(), .001))
    server_type = LoopbackIPv6HTTPServer if ":" in host else LoopbackHTTPServer
    sessions = browser_sessions or BrowserSessions(store, cwd)
    sessions.retain_transport_on_close = retain_transport_on_close
    if admission_paused:
        sessions.admission.pause()
    remote = remote_access or RemoteAccess(store.database_path)
    push = WebPush(store, sessions, remote)
    native = NativePush(store, sessions, remote)
    provider_limits = ProviderLimits(sessions)
    coordination_metrics = CoordinationMetrics(store.database_path, sessions.cwd)
    notification_broadcaster = _NotificationBroadcaster(store, sessions)
    try:
        server = server_type((host, port), _handler(store, parent_session_id, cwd, sessions, csrf_token or secrets.token_urlsafe(32), remote, push, native, provider_limits, coordination_metrics, notification_broadcaster))
    except Exception:
        notification_broadcaster.close()
        coordination_metrics.close()
        push.close()
        native.close()
        sessions.close()
        raise
    server.notification_broadcaster = notification_broadcaster
    server.external_work = sessions.external_work
    server.browser_sessions = sessions
    server.remote_access = remote
    server.web_push = push
    server.native_push = native
    server.coordination_metrics = coordination_metrics
    server.thread_control = ThreadControlWorker(sessions)
    server.app_control = AppControlWorker(sessions, provider_limits)
    sessions.admission.wrap(server.thread_control, "process_once", automatic=True)
    sessions.admission.wrap(server.app_control, "process_once", automatic=True)
    server.runtime_admission_ready = True
    bound_host, bound_port = server.server_address[:2]
    target_host = f"[{bound_host}]" if ":" in str(bound_host) else bound_host
    remote.restore(f"http://{target_host}:{bound_port}")
    try:
        if not admission_paused:
            sessions.start_database_checkpoint()
            sessions.start_search_index()
        push.start()
        native.start()
        server.thread_control.start()
        server.app_control.start()
        sessions.schedules.start()
        sessions.inbox_wake.start()
        sessions.event_subscriptions.start()
        sessions.sidecars.start()
        sessions.reviews.start()
        sessions.watchdog.start()
        sessions.start_residency()
        sessions.dispatch.wake()
        # Standalone distributions can omit application-specific connectors.
        from importlib.util import find_spec
        if find_spec(".stoic_integration", __package__) is not None:
            from .stoic_integration import start_connector
            server.stoic_integration = start_connector(server.external_work)
    except BaseException:
        server.server_close()
        raise
    return server


def serve_ui(
    store: CoordinationStore,
    *,
    host: str = DEFAULT_UI_HOST,
    port: int = DEFAULT_UI_PORT,
    parent_session_id: str | None = None,
    cwd: str | None = None,
    open_browser: bool = True,
    tailscale: bool = False,
    tailscale_port: int = 443,
) -> dict[str, Any]:
    server = make_ui_server(
        store,
        host=host,
        port=port,
        parent_session_id=parent_session_id,
        cwd=cwd,
    )
    bound_host, bound_port = server.server_address[:2]
    url_host = f"[{bound_host}]" if ":" in str(bound_host) else bound_host
    url = f"http://{url_host}:{bound_port}/"
    try:
        if tailscale:
            server.remote_access.enable(tailscale_port)
    except Exception:
        server.server_close()
        raise
    print(json.dumps({"status": "serving", "url": url, "remote_url": server.remote_access.status()["url"]}), flush=True)
    if open_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return {"status": "stopped", "url": url}
