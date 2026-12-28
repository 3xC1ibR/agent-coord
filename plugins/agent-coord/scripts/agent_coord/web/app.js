"use strict";
const $ = id => document.getElementById(id);
const MAX_CACHED_CONVERSATIONS = 64, MAX_RENDERED_CONVERSATIONS = 8;
globalThis.agentCoordEventsConnected = false;
const state = {config: null, sessions: [], organization: {repositories: [], projects: []}, selected: null, detail: null, drafts: new Map(), closing: new Set(), pinning: new Set(), updatingThreads: new Set(), groupExpansion: new Map(), phaseScroll: new Map(), commandFeedback: new Map(), busy: false, quietNext: false, inventoryRevision: 0, listSignature: ""};
state.transport = TurnWork.browserTransport(() => {
  if (!state.mobileChat) return;
  renderTurnElapsed();
  if (state.sessions.length) renderList();
});
TurnWork.connectionStatus = state.transport.status;
window.addEventListener("offline", state.transport.refresh);
window.addEventListener("online", state.transport.refresh);
const persistentConversationCache = (() => {
  const DRAFT_KEY = "agent-coord.drafts.v1";
  // Snapshots here may address saved images by route. Earlier clients render
  // only inline images and keep reading "agent-coord-conversations", so the two
  // formats never share a database; that one is left intact for them.
  const DB_NAME = "agent-coord-conversation-snapshots", STORE = "snapshots";
  let dbPromise = null;
  function readSavedDrafts() {
    try {
      const parsed = JSON.parse(globalThis.localStorage?.getItem(DRAFT_KEY) || "{}");
      if (parsed && typeof parsed === "object") {
        for (const [id, text] of Object.entries(parsed)) {
          if (typeof text === "string" && text) state.drafts.set(id, text);
        }
      }
    } catch { /* Persistent storage is optional. */ }
  }
  let draftTimer = null;
  function flushDrafts() {
    draftTimer = null;
    try {
      const out = {};
      for (const [id, text] of state.drafts.entries()) if (typeof text === "string" && text) out[id] = text;
      globalThis.localStorage?.setItem(DRAFT_KEY, JSON.stringify(out));
    } catch { /* Persistent storage is optional. */ }
  }
  function openDb() {
    if (!globalThis.indexedDB || typeof globalThis.indexedDB.open !== "function") return Promise.resolve(null);
    if (dbPromise) return dbPromise;
    dbPromise = new Promise(resolve => {
      try {
        const request = globalThis.indexedDB.open(DB_NAME, 1);
        request.onupgradeneeded = () => {
          const db = request.result;
          if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE, {keyPath: "id"});
        };
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => resolve(null);
      } catch { resolve(null); }
    });
    return dbPromise;
  }
  readSavedDrafts();
  return {
    saveDraft(id, text) {
      if (!id) return;
      if (text) state.drafts.set(id, text);
      else state.drafts.delete(id);
      if (draftTimer) clearTimeout(draftTimer);
      draftTimer = setTimeout(flushDrafts, 120);
    },
    async loadDetail(id) {
      const db = await openDb();
      if (!db) return null;
      return new Promise(resolve => {
        try {
          const tx = db.transaction(STORE, "readonly");
          const req = tx.objectStore(STORE).get(id);
          req.onsuccess = () => resolve(req.result?.detail || null);
          req.onerror = () => resolve(null);
        } catch { resolve(null); }
      });
    },
    saveDetail(id, detail) {
      if (!id || id === "new-session" || !detail?.work_thread) return;
      openDb().then(db => {
        if (!db) return;
        try {
          const tx = db.transaction(STORE, "readwrite");
          const store = tx.objectStore(STORE);
          store.put({id, updatedAt: Date.now(), detail});
          const keysReq = store.getAllKeys();
          keysReq.onsuccess = () => {
            const keys = keysReq.result || [];
            if (keys.length > MAX_CACHED_CONVERSATIONS) {
              for (const key of keys.slice(0, keys.length - MAX_CACHED_CONVERSATIONS)) {
                if (key !== id && key !== state.selected) store.delete(key);
              }
            }
          };
        } catch { /* Cache writes are best-effort. */ }
      });
    },
  };
})();
window.HTMLPreview?.bind(document, () => state.selected);
state.threadActions = createThreadActions(document, window);
let notifications;
let savedViews;
let navigation;
let conversationSearch;
state.sourceWindowId = window.agentCoordDesktop?.windowId || crypto.randomUUID();
state.paneMode = window.parent !== window && new URLSearchParams(location.search).get("pane") === "1";
if (state.paneMode) state.sourceWindowId = window.parent.agentCoordSourceWindowId || state.sourceWindowId;
window.agentCoordSourceWindowId = state.sourceWindowId;
// A pane reports the device of the window that holds it; only that window has the native bridge.
state.clientDeviceHeaders = globalThis.ActivityCollector?.deviceHeaders?.(
  globalThis.ActivityCollector.clientDevice(state.paneMode ? window.parent : window)) || {};
window.agentCoordFocusMessage = focusAgentMessage;
window.agentCoordOpenMessage = openAgentMessage;
window.agentCoordFocusSearchMessage = focusSearchMessage;
let listRequest = 0;
const base = "/api/browser/";
const sessionPath = id => "sessions/" + encodeURIComponent(id);
const threadPath = id => "threads/" + encodeURIComponent(id);
function node(tag, text, className) { const el = document.createElement(tag); if (text != null) el.textContent = text; if (className) el.className = className; return el; }
// The reporter posts directly: a failed report must never reach showError.
const errorAlerts = createErrorAlertReporter({
  context: () => ({threadId: state.selected, page: location.pathname}),
  send: alert => state.config?.token && fetch(base + "diagnostics/errors", {method: "POST", cache: "no-store", keepalive: true,
    headers: {"Content-Type": "application/json", "X-Agent-Coord-Token": state.config.token}, body: JSON.stringify(alert)}),
});
window.addEventListener("error", event => { errorAlerts.exception(event); });
window.addEventListener("unhandledrejection", event => { errorAlerts.rejection(event); });
const errorNotice = createTransientNotice($("error"), window);
function showError(error) {
  errorAlerts.toast(error);
  const message = error.message || String(error), dialogError = document.querySelector("dialog[open] .dialog-error");
  if (dialogError) { dialogError.hidden = false; dialogError.textContent = message; }
  else {
    const copy = $("error").querySelector("span");
    const changed = $("error").hidden || copy.textContent !== message;
    copy.textContent = message;
    if (changed) errorNotice.show(10000);
  }
}
$("error").querySelector("button").onclick = () => errorNotice.dismiss();
// requestOptions.entity, a {tag, value} object kept by the caller, validates a
// read: an unchanged resource answers 304 and resolves to the same value object.
// An entity created with {text: null} keeps the response text instead; a 304
// then resolves to a newly parsed copy, unaffected by local edits to earlier
// copies, with the validated response's metadata, and sets entity.unmodified.
async function api(path, body, requestOptions = {}) {
  // Reads a response body, reporting each received chunk to an inactivity deadline.
  const responseText = async (response, progress) => {
    if (!progress || !response.body?.getReader) return response.text();
    const reader = response.body.getReader(), decoder = new TextDecoder();
    let text = "";
    for (;;) {
      const {done, value} = await reader.read();
      if (done) return text + decoder.decode();
      progress();
      text += decoder.decode(value, {stream: true});
    }
  };
  const submission = body !== undefined && /^sessions\/([^/]+)\/(messages|queue)$/.exec(path);
  if (submission && !body.action) state.activity?.submission(decodeURIComponent(submission[1]), body);
  const viewMutation = body !== undefined && (path === "views" || path.startsWith("views/"));
  if (viewMutation) ++listRequest;
  const {entity, progress, ...fetchOptions} = requestOptions;
  const options = {cache: "no-store", ...fetchOptions};
  // Conversation reads then address saved images by route instead of embedding them.
  if (body === undefined) options.headers = {...options.headers, "X-Agent-Coord-Image-References": "1"};
  if (submission && !body.action) options.priority = "high";
  if (entity?.tag && (entity.value || entity.text)) options.headers = {...options.headers, "If-None-Match": entity.tag};
  if (body !== undefined) Object.assign(options, {method: "POST", headers: {...options.headers, ...state.clientDeviceHeaders, "Content-Type": "application/json", "X-Agent-Coord-Token": state.config.token}, body: JSON.stringify(body)});
  let address = base + path;
  const visit = path === "activity/events" && body !== undefined && state.config?.interactionContinuity && state.config.visitTransport;
  if (visit && /^http:\/\/127\.0\.0\.1:\d+$/.test(visit.origin) && visit.token) {
    // Long source writes and pagehide keepalives cannot occupy a composer or
    // history connection. A visit token authorizes only this reporting route.
    address = visit.origin + base + path;
    options.headers["X-Agent-Coord-Token"] = visit.token;
    options.credentials = "omit";
    options.redirect = "error";
  }
  const read = body === undefined && (options.method || "GET").toUpperCase() === "GET";
  // Response headers annotate the parsed body; a 304 keeps the validated
  // response's annotations unless its own headers set them.
  const annotate = (result, response, metadata = {}) => {
    Object.assign(result, metadata);
    if (response.headers?.get("X-Ribbon-Transfer-Read-Source") === "serving") result.transferReadSource = "serving";
    if (response.headers?.get("X-Ribbon-Untargeted-Input") === "1") result.acceptsUntargetedInput = true;
    return result;
  };
  const responseMetadata = result => Object.fromEntries(["transferReadSource", "acceptsUntargetedInput"]
    .filter(key => key in result).map(key => [key, result[key]]));
  let tokenRefreshed = false;
  for (let attempt = 0; ; ++attempt) {
    let response, unreadable = false;
    try {
      // Several windows share the same loopback HTTP connection pool. Wait
      // for other windows' background visit writes before occupying a socket.
      // On page exit a keepalive fetch must be registered before the page dies.
      if (path === "activity/events" && state.config?.interactionContinuity && !options.keepalive && globalThis.navigator?.locks) {
        response = await navigator.locks.request("ribbon-field-activity-write", () => fetch(address, options));
      } else response = await fetch(address, options);
      if (address === base + path && ![502, 503, 504].includes(response.status)) state.transport?.received();
      noteRuntimeClock(response);
      progress?.();
      if (response.status === 401 && location.protocol === "https:") location.reload();
      if (response.status === 304 && entity?.text) {
        const result = annotate(JSON.parse(entity.text), response, entity.metadata), metadata = responseMetadata(result);
        // Headers on a 304 update the validated representation's metadata.
        Object.assign(entity, {unmodified: true, metadataChanged: JSON.stringify(metadata) !== JSON.stringify(entity.metadata || {}), metadata});
        return result;
      }
      if (response.status === 304 && entity?.value) return entity.value;
      let result, text;
      try {
        if (entity && "text" in entity) result = JSON.parse(text = await responseText(response, progress));
        else result = progress ? JSON.parse(await responseText(response, progress)) : await response.json();
      }
      catch (error) {
        unreadable = true;
        console.warn("Unreadable API response", {path, status: response.status,
          contentType: response.headers?.get("Content-Type")}, error);
        const sending = body !== undefined && /^sessions\/[^/]+\/(messages|queue)$/.test(path) && !body.action;
        throw new Error(sending
          ? "Could not confirm whether the message was accepted. Your draft is still here; check the conversation before sending again."
          : body !== undefined
            ? "Could not confirm the change. Check the current state before trying again."
            : "Could not refresh the workspace: the server returned an unreadable response. Try again shortly.");
      }
      if (viewMutation) ++listRequest;
      // A restarted backend issues a new change token. It refuses a stale one
      // before reading the request, so the change was not applied and is
      // repeated once with the token this origin now serves.
      if (response.status === 403 && result.error === STALE_CHANGE_TOKEN && body !== undefined && !tokenRefreshed
          && !options.keepalive && address === base + path) {
        tokenRefreshed = true;
        if (await refreshChangeToken(options.headers["X-Agent-Coord-Token"], options.signal)) {
          options.headers["X-Agent-Coord-Token"] = state.config.token;
          continue;
        }
      }
      if (!response.ok) throw Object.assign(new Error(result.error || "Request failed"),
        {status: response.status, code: result.code, path, alertRecorded: response.headers?.get("X-Agent-Coord-Alert-Recorded") === "1"});
      annotate(result, response);
      if (entity && "text" in entity) Object.assign(entity, {tag: response.headers?.get("ETag") || null, text, unmodified: false,
        metadataChanged: false, metadata: responseMetadata(result)});
      else if (entity) Object.assign(entity, {tag: response.headers?.get("ETag") || null, value: result});
      return result;
    } catch (error) {
      if (address === base + path && !options.signal?.aborted && error.name !== "AbortError" &&
          (!response || [502, 503, 504].includes(response.status))) state.transport?.failed();
      // A remote connection can briefly return a proxy page or an incomplete
      // body. Retry a safe read once; writes may already have been accepted.
      if (!read || attempt || options.signal?.aborted || error.name === "AbortError"
          || response?.status === 401
          || response && !unreadable && ![502, 503, 504].includes(response.status)) throw error;
      await new Promise(resolve => setTimeout(resolve, 250));
    }
  }
}
// The refusal ui.py and runtime_edge.py give a change whose token is not current.
const STALE_CHANGE_TOKEN = "Reload Ribbon Field before making changes.";
let changeTokenRefresh = null;
// Replaces a refused change token with the one this origin now serves; true
// when a different token is in place. Only a same-origin page can read the
// configuration, so the token still proves the request came from this app.
async function refreshChangeToken(refused, signal) {
  // An earlier refusal may already have replaced it.
  if (state.config.token && state.config.token !== refused) return true;
  const refresh = changeTokenRefresh ||= (async () => {
    try {
      const response = await fetch(base + "config", {cache: "no-store", signal});
      if (!response.ok) return false;
      const token = (await response.json()).token;
      if (typeof token !== "string" || !token || token === refused) return false;
      state.config.token = token;
      return true;
    } catch { return false; }
  })();
  try { return await refresh; }
  finally { if (changeTokenRefresh === refresh) changeTokenRefresh = null; }
}
// Turn timing compares runtime timestamps with this device's clock. Each
// response's Date header (one-second resolution) estimates the difference;
// offsets within that resolution are treated as agreement.
const RUNTIME_CLOCK_RESOLUTION_SECONDS = 2;
function noteRuntimeClock(response, now = Date.now() / 1000) {
  const runtime = Date.parse(response?.headers?.get?.("Date")) / 1000;
  if (!Number.isFinite(runtime)) return;
  const offset = now - runtime;
  state.runtimeClockOffset = Math.abs(offset) > RUNTIME_CLOCK_RESOLUTION_SECONDS ? offset : 0;
}
async function openMentionFile(ref) {
  const result = await api("files/preview", {root: ref.root, path: ref.path});
  const dialog = node("dialog", null, "file-mention-preview");
  dialog.setAttribute("aria-label", "File preview " + ref.path);
  const close = node("button", "Close");close.type="button";close.onclick=()=>dialog.close();
  dialog.append(node("h2", ref.path), close, node("pre", result.binary ? "Preview unavailable for this file type." : result.text));
  if(result.truncated)dialog.append(node("p", "Preview truncated."));
  dialog.addEventListener("close", ()=>dialog.remove());document.body.append(dialog);dialog.showModal();
}
async function action(fn, button) { if (button) button.disabled = true; try { await fn(); } catch (error) { showError(error); } finally { if (button) button.disabled = false; } }
async function refreshList({background = false, afterMutation = false, priority = background ? "low" : "auto"} = {}) {
  if (state.paneMode) { refreshDecisionsIfDue(background); window.parent.agentCoordPanes?.requestList({background, afterMutation}); return; }
  const view = $("view").value, pending = state.listRefresh;
  // Polls and streamed events must not keep superseding a slow inventory read.
  // Explicit refreshes after user actions still invalidate earlier snapshots.
  if (background && !afterMutation && pending?.view === view && pending.request === listRequest) return pending.promise;
  // Coalesce decisions and schedules with the inventory read. Every WebKit
  // fetch retains memory in the Networking process, so skipped refreshes
  // must not still issue their companion requests.
  refreshDecisionsIfDue(background);
  const refresh = {view, request: ++listRequest};
  state.listRefresh = refresh;
  refresh.promise = loadThreadList(view, refresh.request, {background, priority});
  try { return await refresh.promise; }
  finally { if (state.listRefresh === refresh) state.listRefresh = null; }
}
// Every WebKit fetch retains memory in the Networking process, so background
// refreshes read rarely changing companions on their own slower schedules.
const DECISIONS_REFRESH_INTERVAL = 15000, ORGANIZATION_REFRESH_INTERVAL = 60000;
function refreshDecisionsIfDue(background) {
  if (background && globalThis.agentCoordEventsConnected && state.decisionsReadAt) return;
  if (background && Date.now() - (state.decisionsReadAt || 0) < DECISIONS_REFRESH_INTERVAL) return;
  state.decisionsReadAt = Date.now();
  refreshDecisionsAndSchedules(background);
}
function refreshDecisionsAndSchedules(background = false) {
  state.schedules?.refresh({background}).catch(error => { if (!background || state.schedules?.lastReadAt === undefined) showError(error); });
  state.asks?.refresh({background}).catch(error => { if (!background) showError(error); });
}
async function loadThreadList(view, request, {background = false, priority = "auto"} = {}) {
  const entities = state.inventoryEntities ||= {open: {}, closed: {}};
  // Groups, repositories and saved views change by explicit action; a
  // background refresh reads them at most once a minute.
  const companions = !background || !state.organization || Date.now() - (state.organizationReadAt || 0) >= ORGANIZATION_REFRESH_INTERVAL;
  // Open threads feed every tab's badges, including while browsing a Closed view.
  const [open, closed, organization, views] = await Promise.all([api("threads?archived=false", undefined, {entity: entities.open, priority}),
    view === "archived" ? api("threads?archived=true", undefined, {entity: entities.closed, priority}) : null,
    companions ? api("organization", undefined, {priority}) : null, companions ? api("views", undefined, {priority}) : null]);
  if (request !== listRequest || view !== $("view").value) return;
  if (companions) state.organizationReadAt = Date.now();
  // An unchanged list (304) needs no reprocessing or redraw; relative times
  // still advance twice a minute.
  if (background && !companions && open === state.inventoryOpen && (!closed || closed === state.inventoryClosed)) {
    if (Date.now() - (state.listRenderedAt || 0) >= 30000) { state.listRenderedAt = Date.now(); renderList(); }
    return;
  }
  state.inventoryOpen = open; state.inventoryClosed = closed;
  state.sessions = (closed || open).data.map(overlayPendingAttention);
  state.viewThreads = open.data.map(overlayPendingAttention);
  // Standalone apps have their own storage, and the live desktop tab inventory
  // can be empty after the interface disconnects. Recover first use from the
  // same open inventory we are about to display, before drawing project chrome.
  const selectedThread = state.selected && (state.detail?.work_thread?.thread_id === state.selected
    ? state.detail.work_thread : state.viewThreads.find(thread => thread.thread_id === state.selected));
  const recoveryThreads = selectedThread ? [selectedThread, ...state.viewThreads] : state.viewThreads;
  if ((!state.selected || selectedThread) && !globalThis.agentCoordDesktop && state.folders?.recoverFromThreads?.(recoveryThreads)) {
    state.projectCwd = state.folders.selected.cwd;
    state.threadTabs?.setProject(state.projectCwd);
    if (selectedThread) state.threadTabs?.open?.(selectedThread);
    await savedViews?.setProject(state.projectCwd, state.folders?.selected?.id);
    if (request !== listRequest || view !== $("view").value) return;
  }
  state.inventoryRevision = (state.inventoryRevision || 0) + 1;
  state.agentTreeController?.inventory(state.viewThreads, closed?.data);
  state.threadTabs?.update([...(state.conversationWindow ? state.sessions : state.viewThreads), ...(closed?.data || [])]);
  state.dispatchWorkspace?.update(state.viewThreads, state.detail);
  state.rollUp?.sync(state.viewThreads);
  if (organization) { state.organization = organization; if (state.detail) renderSessionSettings(); }
  for (const field of ["repository", "project"]) {
    const select = $(field), selected = select.value, choices = state.organization[field === "repository" ? "repositories" : "projects"]
      .filter(item => field === "repository" || !item.cwd || inDirectory({cwd: item.cwd}, state.folders?.selected?.cwd)
        || (state.viewThreads || []).some(t => t.project_id === item.id));
    const signature = JSON.stringify(choices);
    if (select.dataset.signature === signature) continue;
    select.dataset.signature = signature;
    select.replaceChildren(new Option(field === "repository" ? "All repositories" : "All groups", ""),
      new Option(field === "repository" ? "No repository" : "No group", threadOrganization.NONE));
    for (const item of choices) {
      const duplicates = choices.filter(other => other.name === item.name).length > 1;
      const option = new Option(item.name + (duplicates && item.root ? " · " + item.root : ""), item.id);
      option.title = item.root || item.name; select.append(option);
    }
    if (selected && ![...select.options].some(option => option.value === selected)) {
      select.append(new Option("Unavailable " + (field === "project" ? "group" : field), selected));
    }
    select.value = selected;
  }
  if (views) savedViews?.sync(views.data, state.organization.projects);
  renderFolders();
  if (view !== $("view").value) return refreshList();
  state.listRenderedAt = Date.now();
  renderList();
}
function currentProjectDispatcher() {
  const cwd = state.folders?.selected?.cwd;
  return DispatchUI.chooseDispatcher(threadsInProject(state.viewThreads || state.sessions), cwd, state.dispatchDock?.preference(cwd).id);
}
function syncDispatcherOverview() {
  if (state.paneMode || !state.dispatchDock) return;
  const thread = currentProjectDispatcher(), cwd = state.folders?.selected?.cwd;
  const button = $("start-dispatcher");
  button.textContent = state.dispatchStarting ? "Starting dispatcher…" : thread ? "Open dispatcher ↗" : "Start dispatcher ↗";
  button.disabled = !state.dispatchReady || !!state.dispatchStarting || !cwd;
  button.title = cwd ? "Send work to the right conversation in this project" : "Open a project to start a dispatcher";
  // Dispatcher mode is an explicit destination; visiting the overview never
  // opens it implicitly or changes the user's saved overview filters.
}
async function startDispatcher() {
  if (!state.dispatchReady || state.dispatchStarting || state.busy || !state.folders?.selected?.cwd) return;
  const cwd = state.folders.selected.cwd, revision = state.navigationRevision;
  state.dispatchStarting = true; syncDispatcherOverview();
  try {
    let thread = currentProjectDispatcher();
    if (!thread) {
      // Keep a successfully created identity if configuring it fails, so retrying
      // this action does not create another conversation.
      const pending = state.dispatcherCreates ||= new Map();
      let id = pending.get(cwd);
      if (!id) {
        const created = await api("sessions", {...sessionContext(), name: "Dispatcher", client: "codex", yolo: false});
        id = created.session.thread_id; pending.set(cwd, id);
      }
      await api(sessionPath(id) + "/dispatch", {enabled: true});
      thread = {thread_id: id}; pending.delete(cwd);
    }
    state.dispatchDock.remember(cwd, {id: thread.thread_id, hidden: false});
    // Creating a dispatcher must not pull the user back after navigation.
    if (cwd === state.folders.selected?.cwd && revision === state.navigationRevision) {
      await select(thread.thread_id, {dock: true});
    }
    await refreshList();
  } finally { state.dispatchStarting = false; syncDispatcherOverview(); }
}
$("start-dispatcher").onclick = () => action(startDispatcher);
$("dispatcher-hide").onclick = () => {
  state.dispatchDock.remember(state.projectCwd, {hidden: true}); goHome();
};
$("dispatcher-open").onclick = () => {
  if (state.dispatchWorkspace?.active) state.dispatchDock.expand(true);
  else action(() => select(state.selected));
};
$("dispatcher-permissions").onclick = event => openSessionPermissions(event);
function sessionContext() {
  return newThreadContext(state.organization, {project: $("project").value}, state.folders?.selected);
}
function threadsInProject(threads) {
  if (savedViews?.workspaceThreads) return savedViews.workspaceThreads(threads);
  return threads.filter(thread => inProject(thread, state.folders?.selected?.id));
}
async function switchProject({restoreConversation = true, preserveRollUp = false, awaitInventory = true, renderOverview = true} = {}) {
  const cwd = state.folders.selected?.cwd || "";
  if (state.projectCwd === cwd) { renderFolders(); return; }
  // Keep in-memory drafts and tiled destinations as well as the saved tab.
  const destinations = state.projectDestinations ||= new Map(), panes = globalThis.agentCoordPanes;
  destinations.set(state.projectCwd, {tab: state.threadTabs?.selected,
    tiled: !!panes?.active && !state.dispatchWorkspace?.active, returnTarget: panes?.layout?.returnTarget});
  goHome({restoreDispatcher: false, rememberTab: false, preserveRollUp, render: false});
  const drafts = state.projectDrafts ||= new Map();
  drafts.set(state.projectCwd, {detail: state.newSessionDraft, text: state.drafts.get("new-session")});
  const draft = drafts.get(cwd);
  state.newSessionDraft = draft?.detail || null;
  state.drafts.set("new-session", draft?.text || "");
  state.projectCwd = cwd;
  state.projectScratchpad?.setProject(state.folders.selected);
  state.threadTabs?.setProject(cwd);
  state.dispatchRestore = true;
  // Restore the visible destination before any network request. Cached history,
  // drafts and reading positions are already available in this window.
  const viewsReady = savedViews.setProject(cwd, state.folders?.selected?.id).then(() => {
    if (state.projectCwd === cwd && renderOverview) renderList();
  });
  let opening;
  if (restoreConversation && cwd) {
    const destination = destinations.get(cwd);
    if (destination?.tiled) {
      const revision = state.navigationRevision;
      opening = viewsReady.then(() => {
        // Pane layouts belong to a saved view, so use the destination's filters.
        if (state.projectCwd !== cwd || state.navigationRevision !== revision) return;
        panes?.restoreView();
        if (panes?.active) panes.layout.returnTarget = destination.returnTarget;
        navigation?.remember();
      });
    } else opening = restoreProjectTab(destination ? destination.tab : state.threadTabs?.destination(), {refreshInventory: false});
  }
  renderFolders(); navigation?.remember();
  await Promise.all([viewsReady, opening]);
  if (state.projectCwd !== cwd) return;
  const inventory = refreshList({background: true}).then(() => {
    if (state.projectCwd === cwd && !state.selected) savedViews.restoreScroll();
  });
  if (awaitInventory) await inventory; else inventory.catch(error => showError(error));
}
async function restoreProjectTab(id = state.threadTabs?.destination(), {refreshInventory = true} = {}) {
  const cwd = state.projectCwd;
  if (!cwd) return;
  if (id === "project-scratchpad") { openProjectScratchpad(); return; }
  if (!id || !state.threadTabs?.items.some(item => item.thread_id === id)
      || id === "new-session" && !state.newSessionDraft) return;
  const opening = select(state.threadTabs?.conversationFor?.(id) || id, {tabId: id, focus: false, stayInProject: true, refreshInventory});
  const revision = state.navigationRevision;
  try { await opening; }
  catch (error) {
    if (state.projectCwd !== cwd || state.navigationRevision !== revision) return;
    if (state.selected === id) goHome({restoreDispatcher: false});
    // Missing conversations fall back to Overview; temporary failures stay visible.
    if (error.status !== 404) throw error;
  }
}
async function openProjectDirectory(cwd, {preserveRollUp = false, forConversation = false, projectId = null} = {}) {
  if (!cwd) return;
  if (projectId ? state.folders.selected?.id === projectId : state.folders.selected?.cwd === cwd) return;
  // A saved conversation remains accessible if its directory was moved/deleted.
  // New session creation still validates the directory on the server.
  const project = (projectId && state.workspaceProjects?.find(item => item.id === projectId))
    || state.workspaceProjects?.find(item => item.default_cwd === cwd || item.cwd === cwd);
  if (project) state.folders.adopt({...project, cwd});
  else await state.folders.open(cwd);
  // Opening a conversation in another project must not wait for that
  // project's thread list or draw its overview first; the conversation does.
  await switchProject({restoreConversation: false, preserveRollUp, awaitInventory: !forConversation, renderOverview: !forConversation});
}
function renderFolders() {
  if (state.workspaceProjects) for (const project of state.folders?.projects || []) {
    if (!state.workspaceProjects.some(item => item.id === project.id)) state.workspaceProjects.push(project);
  }
  const cwd = state.folders?.selected?.cwd || "";
  $("overview-workspace").textContent = cwd;
  $("overview-workspace").title = cwd;
  $("overview-workspace").hidden = !cwd;
  state.projectScratchpad?.setProject(state.folders?.selected);
  $("open-project-scratchpad").disabled = !state.projectScratchpad?.available;
  if (!state.folderPicker) return;
  let context;
  try { context = sessionContext(); } catch { /* Keep unavailable filters visible until the user changes them. */ }
  state.folderPicker.render(context, !state.folders.selected);
  state.projectTabs?.render((state.viewThreads || state.sessions || []).filter(t => !state.pendingCloses?.has(t.thread_id)));
  document.body.classList.toggle("no-project", !state.folders.selected);
}
function relativeTime(timestamp) {
  const minutes = Math.max(0, Math.floor((Date.now() / 1000 - Number(timestamp)) / 60));
  if (!Number.isFinite(minutes)) return "";
  if (minutes < 1) return "Just now";
  if (minutes < 60) return minutes + "m ago";
  if (minutes < 1440) return Math.floor(minutes / 60) + "h ago";
  return Math.floor(minutes / 1440) + "d ago";
}
async function toggleThreadPinned(thread) {
  const id = thread.thread_id;
  if (state.pinning.has(id)) return;
  state.pinning.add(id); renderList();
  try {
    const updated = await api(threadPath(id), {pinned: !thread.pinned});
    state.sessions = state.sessions.map(item => item.thread_id === id ? {...item, pinned: updated.pinned} : item);
    if (state.detail?.work_thread.thread_id === id) state.detail.work_thread.pinned = updated.pinned;
    await refreshList();
  } finally {
    state.pinning.delete(id); renderList();
  }
}
async function toggleThreadQuiet(thread) {
  // Quiet threads notify and enter Attention only for failures and requests.
  const id = thread.thread_id;
  const updated = await api(threadPath(id), {quiet: !thread.quiet});
  state.sessions = state.sessions.map(item => item.thread_id === id ? {...item, quiet: updated.quiet} : item);
  if (state.detail?.work_thread.thread_id === id) state.detail.work_thread.quiet = updated.quiet;
  await refreshList();
}
async function toggleBackgroundActivity(thread) {
  // Saved with the thread, so the Mac app, browsers and phones show the same timeline.
  const id = thread.thread_id;
  const current = state.detail?.work_thread?.thread_id === id ? state.detail.work_thread : thread;
  const updated = await api(threadPath(id), {collapse_background_activity: !current.collapse_background_activity});
  const value = !!updated.collapse_background_activity;
  state.sessions = state.sessions.map(item => item.thread_id === id ? {...item, collapse_background_activity: value} : item);
  if (state.detail?.work_thread.thread_id === id) {
    state.detail.work_thread.collapse_background_activity = value;
    renderThread(); renderTimeline();
  }
}
async function updateThreadAttention(thread, body) {
  const id = thread.thread_id;
  if (state.updatingThreads.has(id)) return false;
  const patch = body.snoozed_until === undefined ? null : {snoozed_until: body.snoozed_until,
    attention: "later", snoozed: true, snooze_due: false, needs_attention: false, attention_reason: null};
  const current = state.sessions.find(item => item.thread_id === id) || thread;
  const previous = Object.fromEntries(Object.keys(patch || {}).map(key => [key, current[key]]));
  state.attentionMutations ||= new Map();
  const revision = (state.attentionMutations.get(id)?.revision || 0) + 1;
  state.attentionMutations.set(id, {revision, pending: patch, patch});
  ++listRequest; // Discard list snapshots requested before the user's action.
  if (patch) applyAttentionFields(id, patch);
  state.updatingThreads.add(id); renderList();
  try {
    const updated = await api(threadPath(id), body);
    const authoritative = patch ? Object.fromEntries(Object.keys(patch).map(key => [key, updated[key]])) : updated;
    if (patch) applyAttentionFields(id, authoritative);
    else {
      state.sessions = state.sessions.map(item => item.thread_id === id ? updated : item);
      if (state.detail?.work_thread.thread_id === id) { state.detail.work_thread = updated; renderThread(); }
      state.viewThreads = state.viewThreads?.map(item => item.thread_id === id ? updated : item);
    }
    state.attentionMutations.set(id, {revision: revision + 1, patch: authoritative});
    return true;
  } catch (error) {
    if (patch) applyAttentionFields(id, previous);
    state.attentionMutations.set(id, {revision: revision + 1, patch: previous});
    throw error;
  } finally {
    ++listRequest; // Pending reads cannot overwrite the reconciled result or rollback.
    state.updatingThreads.delete(id);
    if (state.snoozingThread?.thread_id === id) {
      state.snoozingThread = state.sessions.find(item => item.thread_id === id) || state.snoozingThread;
      $("save-snooze").disabled = false;
    }
    if (state.detail?.work_thread.thread_id === id) renderThread();
    state.inventoryRevision = (state.inventoryRevision || 0) + 1;
    renderList();
  }
}
function applyAttentionFields(id, fields) {
  for (const key of ["sessions", "viewThreads"]) {
    if (state[key]) state[key] = state[key].map(item => item.thread_id === id ? {...item, ...fields} : item);
  }
  state.inventoryRevision = (state.inventoryRevision || 0) + 1;
  if (state.detail?.work_thread.thread_id === id) {
    Object.assign(state.detail.work_thread, fields); renderThread();
  }
}
function overlayPendingAttention(thread) {
  const patch = state.attentionMutations?.get(thread.thread_id)?.pending;
  return patch ? {...thread, ...patch} : thread;
}
function reconcileAttentionSnapshot(thread, revision) {
  const mutation = state.attentionMutations?.get(thread.thread_id);
  const patch = mutation?.pending || (mutation && mutation.revision !== revision ? mutation.patch : null);
  return patch ? {...thread, ...patch} : thread;
}
async function markThreadHandled(thread) {
  if (!thread.can_handle_response || state.updatingThreads.has(thread.thread_id)) return;
  const ticket = state.rollUp?.ticket(thread.thread_id);
  // A paused inbox (often a failed agent's) has no result receipt; its displayed key acknowledges it.
  const pause = thread.attention_key?.startsWith("wake:") ? {handled_attention_key: thread.attention_key} : {};
  if (await updateThreadAttention(thread, {handled: true, ...pause,
    handled_checkpoint_id: thread.checkpoint?.id || 0, handled_completion_id: thread.turn_completion?.id || 0}) === false) return;
  state.threadActions?.notify("dismiss:" + thread.thread_id,
    "Update dismissed · Thread remains in " + (thread.attention === "later" ? "Later" : "Now"));
  await state.rollUp?.responded(ticket);
  await refreshList();
}
// The inbox's Mark read button, its row menu and the Working set share one read receipt.
async function markThreadRead(thread) {
  await api(threadPath(thread.thread_id), {seen: true, auto_handle: true, seen_checkpoint_id: thread.checkpoint?.id || 0,
    seen_completion_id: thread.turn_completion?.id || 0});
  await refreshList();
}
async function toggleThreadLater(thread) {
  await updateThreadAttention(thread, {attention: thread.attention === "later" ? "now" : "later"});
}
function snoozeTime(choice, custom, now = new Date()) {
  let date;
  if (choice === "tomorrow") {
    date = new Date(now); date.setDate(date.getDate() + 1); date.setHours(9, 0, 0, 0);
  } else if (choice === "custom") date = new Date(custom);
  else if (["1", "3"].includes(choice)) date = new Date(now.getTime() + Number(choice) * 3600000);
  if (!date || !Number.isFinite(date.getTime()) || date <= now) throw new Error("Choose a time in the future.");
  return date.getTime() / 1000;
}
function snoozeLabel(thread) {
  return thread.snooze_due ? "Reminder" : thread.snoozed ? "Until " + new Date(thread.snoozed_until * 1000).toLocaleString([], {
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  }) : "";
}
function openThreadSnooze(thread) {
  state.snoozeDialogRevision = (state.snoozeDialogRevision || 0) + 1;
  state.snoozingThread = thread;
  $("snooze-form").reset(); $("snooze-custom-label").hidden = true; $("snooze-custom").required = false;
  $("snooze-error").hidden = true;
  $("save-snooze").disabled = state.updatingThreads.has(thread.thread_id);
  $("snooze-thread").textContent = thread.title;
  $("snooze-duration").value = "none";
  $("snooze-policy").textContent = "New results can appear in Attention. The thread stays in Later and the agent can keep working.";
  if (thread.snoozed_until > Date.now() / 1000) {
    const date = new Date(thread.snoozed_until * 1000);
    const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
    $("snooze-duration").value = "custom";
    $("snooze-custom").value = local.toISOString().slice(0, 16);
    $("snooze-custom-label").hidden = false; $("snooze-custom").required = true;
    $("snooze-policy").textContent = "Bring back to Attention at this time. Notifications stay quiet until then; the agent can keep working.";
  }
  $("snooze-dialog").showModal(); $("snooze-duration").focus();
}
async function snoozeThread(thread, deadline) {
  const ticket = state.rollUp?.ticket(thread.thread_id);
  if (await updateThreadAttention(thread, {snoozed_until: deadline}) !== false) await state.rollUp?.responded(ticket);
}
async function resumeThreadSnooze(thread) {
  const ticket = state.rollUp?.ticket(thread.thread_id);
  if (await updateThreadAttention(thread, {resume_snooze: thread.snoozed_until}) === false) return;
  await state.rollUp?.responded(ticket);
  await refreshList();
}
function threadCard(thread, compact = false, inAttention = false, family) {
  const reason = threadGrouping.reason(thread);
  const acknowledged = threadGrouping.acknowledgedRequest(thread);
  const needsInput = threadGrouping.awaitsUser(thread) && ["blocked", "review"].includes(reason.key);
  const {key: status, label: statusLabel} = threadGrouping.status(thread);
  const button = node("button", null, "session" + (compact ? " compact" : "") + (status === "running" ? " active-thread" : "") + (needsInput ? " needs-attention" : "") + (state.selected === thread.thread_id ? " selected" : ""));
  if (!compact && !inAttention) button.className += " card-age-" + threadGrouping.cardAge(thread);
  const hasResponse = status !== "running" && Boolean(thread.turn_completion && thread.turn_completion.status !== "interrupted");
  if (hasResponse) {
    button.className += thread.unread_result ? " response-unread" : " response-read";
    button.setAttribute("aria-description", thread.unread_result ? "Unread response" : "Read response");
  }
  button.dataset.thread = thread.thread_id;
  button.title = thread.title;
  button.setAttribute("aria-current", state.selected === thread.thread_id ? "true" : "false");
  const title = node("div", null, "session-title");
  if (compact) {
    const mark = family.mark;
    const request = family.request || statusLabel;
    const condition = mark === "failed" ? "Failed" : mark === "request" ? family.label || request
      : mark === "working" ? "Working" : mark === "reply" ? "Unread result" : statusLabel;
    if (mark || !thread.pinned) title.append(sidebarMark(mark, condition));
    if (thread.pinned) {
      const pin = node("span", null, "sidebar-pin");
      pin.setAttribute("role", "img");
      pin.setAttribute("aria-label", "Pinned");
      pin.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="m14 3 7 7-3 1-4 5v4L4 10h4l5-4zM9 15l-6 6"/></svg>';
      title.append(pin);
    }
    title.append(node("span", thread.title));

    button.append(title);
    if ((mark === "request" || mark === "failed") && !family.total)
      button.append(node("small", condition, "sidebar-condition" + (mark === "failed" ? " sidebar-failure" : "")));
    if (thread.creation_mode === "orchestration" && thread.cwd) {
      const folder = node("small", thread.cwd.split("/").filter(Boolean).pop() || "/", "placement-label");
      folder.title = "Working folder: " + thread.cwd;
      button.append(folder);
    }
    if (snoozeLabel(thread)) button.append(node("small", snoozeLabel(thread), "placement-label"));
  } else {
    title.append(node("span", thread.title));
    const failed = status !== "running" && (thread.response_state === "failed" || thread.turn_completion?.status === "failed");
    const stateLabel = failed ? "Failed" : (inAttention && status !== "running" && !acknowledged ? reason.label : statusLabel).replace(/^✓\s*/, "");
    title.append(node("span", stateLabel, status === "running" && statusLabel === "Working" ? "sr-only" : "card-state " + (failed ? "failed" : needsInput ? "waiting" : status)));
    const progress = thread.checkpoint?.summary || thread.original_request || "Ready for your first message.";
    // The name identifies the conversation; this saved update describes its latest work.
    const outcome = status === "running" ? "" : thread.turn_completion?.status === "failed" ? "Failed: " :
      thread.turn_completion?.status === "interrupted" ? "Stopped: " : thread.work_phase === "finished" ? "Completed: " : "";
    const summary = outcome + progress;
    const snippet = node("p", summary, "thread-snippet work-summary"); snippet.title = summary;
    const meta = node("div", null, "card-meta");
    const logo = globalThis.providerLogo?.(thread.client, {codex: "OpenAI · Codex", claude: "Anthropic · Claude Code",
      muse: "Meta · Muse Code", kimi: "Moonshot · Kimi Code", antigravity: "Google · Antigravity"}[thread.client]);
    if (logo) meta.append(logo);
    if (thread.creation_mode === "orchestration" && thread.cwd) {
      const folder = node("span", thread.cwd.split("/").filter(Boolean).pop() || "/", "placement-label");
      folder.title = "Working folder: " + thread.cwd;
      meta.append(folder);
    }
    if (thread.attention === "later") meta.append(node("span", "Later", "placement-label"));
    const source = inAttention && globalThis.TurnNotifications?.sourceLabel(thread, state.config?.notificationPreferences?.distinguish_standing);
    if (source) meta.append(node("span", source, "placement-label"));
    if (snoozeLabel(thread)) meta.append(node("span", snoozeLabel(thread), "placement-label"));
    if (thread.unread && !thread.unread_result && !inAttention) meta.append(node("span", "New checkpoint", "unread-mark"));
    const activityAt = threadGrouping.activityAt(thread);
    const time = node("span", relativeTime(activityAt), "card-time");
    if (activityAt) time.title = "Last activity: " + new Date(activityAt * 1000).toLocaleString();
    meta.append(time);
    const content = inAttention ? node("div", null, "attention-copy") : button;
    if (inAttention) button.append(content);
    content.append(title, snippet);
    if (!thread.checkpoint_stale && thread.checkpoint?.next_action && !(acknowledged && thread.checkpoint.next_actor === "user")) {
      const next = node("div", null, "next-action"), copy = node("span", null, "next-copy");
      const actor = {user: "Your next step", agent: "Up next", external: "Waiting on"}[thread.checkpoint.next_actor] || "Next";
      copy.append(node("span", actor + " · ", "next-label"), document.createTextNode(thread.checkpoint.next_action));
      next.append(node("span", "↳"), copy); next.title = thread.checkpoint.next_action; content.append(next);
    }
    if (thread.checkpoint_stale) content.append(node("small", "New activity since this checkpoint", "stale-checkpoint"));
    content.append(meta);
  }
  if (thread.dispatcher) {
    const designation = node("span", "Dispatcher", "dispatcher-designation");
    (compact ? title : button.querySelector(".card-meta")).append(designation);
  }
  // A provider's own subagent is designated as a role is; it can be read, never addressed.
  if (thread.native_subagent) (compact ? title : button.querySelector(".card-meta")).append(node("span", "Subagent", "role-designation"));
  if (thread.role) {
    const designation = node("span", thread.role.name, "role-designation");
    designation.title = "Role: " + thread.role.name;
    (compact ? title : button.querySelector(".card-meta")).append(designation);
  }
  button.onclick = () => action(() => select(thread.attention_target_thread_id || thread.thread_id));
  if (!compact && thread.attention !== "archived") {
    button.draggable = true; button.dataset.dragThread = thread.thread_id;
    const card = node("div", null, "thread-card" + (inAttention ? " attention-card" : ""));
    if (hasResponse) card.className += thread.unread_result ? " response-unread" : " response-read";
    const close = node("button", "×", "card-close");
    const label = (["running", "needs input"].includes(thread.status) && !thread.native_subagent ? "Stop and close " : "Close ") + thread.title;
    close.type = "button";
    close.dataset.thread = thread.thread_id; close.dataset.action = "close";
    close.title = label;
    close.setAttribute("aria-label", label);
    close.disabled = state.closing.has(thread.thread_id);
    close.onclick = event => {
      event.stopPropagation();
      action(() => toggleThreadClosed(thread), close);
    };
    card.append(button);
    if (thread.created_by_thread_id) {
      card.className += " has-app-agent";
      card.append(appAgentIndicator(thread));
    }
    const actions = node("div", null, "card-actions");
    function addAction(label, name, callback, target = actions) {
      const control = node("button", label, "quiet");
      control.type = "button"; control.dataset.thread = thread.thread_id; control.dataset.action = name;
      control.setAttribute("aria-label", label + " · " + thread.title);
      control.disabled = state.closing.has(thread.thread_id) || state.updatingThreads.has(thread.thread_id);
      control.onclick = event => { event.stopPropagation(); action(callback); };
      target.append(control);
    }
    // Peek is shown only where hover is unavailable (phones and touch); see thread-hover.css.
    const peek = node("button", "Peek", "quiet card-peek");
    peek.type = "button"; peek.dataset.thread = thread.thread_id; peek.dataset.action = "peek";
    peek.setAttribute("aria-label", "Peek · " + thread.title);
    peek.onclick = event => { event.stopPropagation(); globalThis.threadHover?.open(peek, thread.thread_id); };
    actions.append(peek);
    const childCount = state.agentTreeController?.childCount(thread.thread_id) || 0;
    if (childCount) addAction("⑂ " + (state.agentTreeController.familyLabel?.(thread.thread_id) || childCount + (childCount === 1 ? " agent" : " agents")), "agent-tree",
      () => state.agentTreeController.open(thread.thread_id));
    const endActions = node("div", null, "card-end-actions");
    if (thread.can_handle_response) addAction("Dismiss", "handle", () => markThreadHandled(thread), endActions);
    if (thread.snooze_due) addAction("Dismiss reminder", "resume-snooze", () => resumeThreadSnooze(thread), endActions);
    if (endActions.children.length) actions.append(endActions);
    const titleActions = node("div", null, "card-title-actions");
    const more = node("button", "…", "card-more");
    more.type = "button"; more.title = "Thread options";
    more.dataset.thread = thread.thread_id; more.dataset.action = "more";
    more.setAttribute("aria-label", "Thread options · " + thread.title);
    more.setAttribute("aria-haspopup", "menu"); more.setAttribute("aria-expanded", "false");
    more.disabled = state.closing.has(thread.thread_id) || state.updatingThreads.has(thread.thread_id);
    more.onclick = event => state.threadActions.showMenu(more, thread.title, threadMenuItems(thread), event);
    titleActions.append(more, close);
    card.append(titleActions);
    if (actions.children.length) card.append(actions);
    return card;
  }
  if (!compact && thread.created_by_thread_id) {
    const card = node("div", null, "thread-card has-app-agent");
    card.append(button, appAgentIndicator(thread));
    return card;
  }
  return button;
}
async function respondFromList(thread) {
  await select(thread.thread_id);
  const inspector = state.asks?.thread;
  if (state.selected !== thread.thread_id || inspector?.thread !== thread.thread_id) return;
  const id = thread.open_ask?.id;
  if (thread.status !== "needs input" && id != null && inspector.openItems?.some(ask => ask.id === id && !ask.snoozed)) inspector.open(id);
}
function threadMenuItems(thread, {inbox = false, response = null, includeClose = false, onClose = null} = {}) {
  thread = {...thread};
  const revision = state.navigationRevision;
  const selection = state.selected;
  const moveReason = threadMoveUnavailable(thread, {inbox});
  const offersFork = ["codex", "claude"].includes(thread.client);
  const schedule = {section: inbox ? "organization" : "attention", wide: !inbox,
    label: thread.attention === "later" ? "Change return time…" : "Move to Later…", run: () => openThreadSnooze(thread)};
  const items = [
    {section: "organization", wide: inbox && !offersFork, label: thread.project_id ? "Change group" : "Add to group", run: () => action(() => organizeThread(thread))},
    {section: "organization", wide: !inbox, label: "Move to project…", run: () => action(() => openWorkspaceProjectMove(thread))},
    ...(inbox ? [schedule] : []),
    {section: "organization", wide: true, title: inbox && moveReason, label: "Move working directory…", disabled: !!moveReason, run: () => openThreadMove(thread)},
    {section: "attention", label: thread.pinned ? "Unpin" : "Pin", run: () => action(() => toggleThreadPinned(thread))},
    {section: "attention", label: thread.quiet ? "Turn off quiet" : "Make quiet", run: () => action(() => toggleThreadQuiet(thread))},
  ];
  if (!inbox) items.push(schedule);
  if (offersFork) items.unshift({section: "organization", label: "Fork", disabled: !thread.can_fork || state.forking,
    run: () => action(() => forkThread(undefined, thread.thread_id))});
  if (thread.browser_session && thread.attention !== "archived") items.push({section: "agents", label: thread.dispatcher ? "Stop using as dispatcher" : "Use as dispatcher", run: () => action(() => toggleDispatcher(thread))});
  if (thread.browser_session && thread.attention !== "archived") items.push({section: "agents", label: "Attach sidecar…", run: () => action(() => state.sidecars.open(thread))});
  if (thread.browser_session && thread.attention !== "archived") items.push({section: "agents", label: thread.role ? "Change role…" : "Assign role…", run: () => action(() => openRoleDialog(thread))});
  if (thread.attention !== "archived" && (thread.browser_session || thread.supervised_by_user || thread.supervisor_thread_id || thread.created_by_thread_id))
    items.push({section: "agents", label: thread.supervisor_thread_id || thread.created_by_thread_id ? "Change supervisor…" : "Assign supervisor…", run: () => openSupervisorDialog(thread)});
  if (thread.attention === "later") items.unshift({wide: inbox, label: "Move to Now", run: () => action(() => toggleThreadLater(thread))});
  if (inbox && thread.attention !== "archived") {
    // The same rule as the row's Dismiss action; live approvals and blocking questions resolve only by answering.
    if (WorkingSet.markable(thread)) items.unshift({label: "Mark as read", secondary: response === "Answer", run: () => action(() => markThreadRead(thread))});
    if (WorkingSet.dismissible(thread))
      items.unshift({label: "Dismiss from Attention", run: () => action(() => markThreadHandled(thread))});
    if (response) items.unshift({label: response, run: () => action(() => respondFromList(thread))});
  }
  if ((inbox || includeClose) && thread.attention !== "archived") {
    // Phone rows keep one options control; Close lives here instead of beside it.
    const interruptStatus = thread.native_subagent ? "" :
      thread.status === "running" ? "Working" : thread.status === "needs input" ? "Needs input" : "";
    items.push({section: "closure", wide: true, interruptStatus, label: interruptStatus ? "Stop and close" : "Close thread",
      run: () => action(() => (onClose ? onClose(thread) : toggleThreadClosed(thread)))});
  }
  return items.map(({run, ...item}) => ({...item, run: () => {
    if (state.selected === selection && state.navigationRevision === revision) return run();
  }}));
}
function appAgentIndicator(thread) {
  const creator = thread.created_by || state.sessions.find(t => t.thread_id === thread.created_by_thread_id);
  const available = creator?.available ?? state.sessions.some(t => t.thread_id === thread.created_by_thread_id);
  const label = "App agent · Created by " + (creator?.title || "another agent") + (available ? "" : " (unavailable)");
  const control = node("button", null, "card-app-agent");
  control.type = "button";
  control.dataset.thread = thread.created_by_thread_id; control.dataset.action = "creator";
  control.setAttribute("aria-label", label);
  control.setAttribute("aria-disabled", String(!available));
  // A branch leading into a window distinguishes an app agent from a Git fork.
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  for (const [key, value] of Object.entries({viewBox: "0 0 20 20", fill: "none", stroke: "currentColor", "stroke-width": "1.5", "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true", focusable: "false"})) icon.setAttribute(key, value);
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", "M4 5.5v9m0-4.5h5M9 7h9M10.5 4.5h6A1.5 1.5 0 0 1 18 6v8a1.5 1.5 0 0 1-1.5 1.5h-6A1.5 1.5 0 0 1 9 14V6a1.5 1.5 0 0 1 1.5-1.5ZM5.5 4A1.5 1.5 0 1 1 4 2.5 1.5 1.5 0 0 1 5.5 4ZM5.5 16A1.5 1.5 0 1 1 4 14.5 1.5 1.5 0 0 1 5.5 16Z");
  icon.append(path);
  const tooltip = node("span", label, "card-app-agent-tooltip");
  tooltip.setAttribute("aria-hidden", "true");
  control.append(icon, tooltip);
  control.onclick = event => { event?.stopPropagation(); if (available) action(() => select(thread.created_by_thread_id)); };
  return control;
}
function groupHeading(label, tag = "div") {
  const heading = node(tag, null, "group-heading");
  heading.append(node("h2", label));
  return heading;
}
function associationLabel(thread) {
  return thread.project_name ? "Group: " + thread.project_name : "No group";
}
function renderClosedToggle() {
  const placement = $("view").value;
  const archived = placement === "archived";
  $("show-now").setAttribute("aria-pressed", String(!["later", "archived"].includes(placement)));
  $("show-later").setAttribute("aria-pressed", String(placement === "later"));
  $("show-closed").setAttribute("aria-pressed", String(archived));
  $("show-closed").title = archived ? "Return to open threads" : "Show closed threads";
}
function renderList() {
  globalThis.agentCoordSendWork?.syncOverview();
  if (state.paneMode) { renderStatus(); return; }
  if (state.dispatchDock) syncDispatcherOverview();
  renderClosedToggle();
  const badgeThreads = (state.viewThreads || state.sessions).filter(t => !state.pendingCloses?.has(t.thread_id));
  savedViews?.render(savedViews?.workspaceThreads ? badgeThreads : threadsInProject(badgeThreads));
  // Project tabs follow the layout and the List's 24-hour window, as the group tabs do.
  state.projectTabs?.render(badgeThreads);
  if (conversationSearch?.update()) {
    if ($("atlas-overview")) $("atlas-overview").hidden = true;
    if ($("working-set-overview")) $("working-set-overview").hidden = true;
    if ($("thread-list-overview")) $("thread-list-overview").hidden = true;
    renderStatus(); return;
  }
  const query = $("search").value.trim().toLocaleLowerCase();
  const workspaceThreads = threadsInProject(state.sessions).filter(t => !state.pendingCloses?.has(t.thread_id));
  const projectThreads = workspaceThreads.filter(t => threadOrganization.matches(t, "", $("project").value));
  const workingSet = state.overviewLayout?.mode === "working-set";
  // The List keeps its rows during a search; threads whose saved messages match also qualify.
  const listSearch = state.overviewLayout?.mode === "list" && query ? conversationSearch : null;
  const messageMatches = listSearch?.matches() ?? listSearch?.listResult?.items;
  const matchesView = t => {
    const placed = workingSet && t.attention === "later" && ["active", "completed"].includes($("view").value) ? {...t, attention: "now"} : t;
    const view = {show: $("view").value, phase: $("phase-filter").value};
    return threadViews.matches(placed, {...view, search: query}) ||
      Boolean(messageMatches?.has(t.thread_id) && threadViews.matches(placed, view));
  };
  const threads = projectThreads.filter(matchesView);
  // The map keeps neighboring groups available while the tabs own selection.
  const groupPages = workingSet || state.overviewLayout?.mode === "list";
  const workingThreads = groupPages && savedViews?.activeId.startsWith("group-") ? workspaceThreads.filter(matchesView) : threads;
  const upcoming = upcomingSchedules(query);
  const archived = $("view").value === "archived";
  const groupBy = $("group-by").value;
  $("group-by-domain").setAttribute("aria-pressed", String(groupBy === "domain"));
  const viewId = (state.projectCwd || "") + ":" + (savedViews?.activeId || "all");
  const threadsStamp = threads.map(t => [t.thread_id, t.updated_at, t.title, t.status, t.work_phase,
    t.response_state, t.unread_result, t.unread, t.needs_attention, t.attention, t.attention_reason,
    t.snoozed, t.snoozed_until, t.pinned, t.quiet, t.project_id, t.domain, t.supervisor_thread_id,
    t.handled_checkpoint_id, t.handled_completion_id, t.checkpoint?.id, t.checkpoint?.summary, t.turn_completion?.id,
    threadGrouping.status(t).label].join(":")).join(";");
  const signature = [
    state.overviewLayout?.mode || "list",
    state.inventoryRevision || 0,
    state.agentTreeController?.revision || 0,
    threadsStamp,
    upcoming.map(u => u.id || u.next_run_at || "").join(","),
    state.selected || "",
    [...(state.closing || [])].join(","),
    [...state.pinning].join(","),
    [...state.updatingThreads].join(","),
    archived ? "1" : "0",
    query,
    $("phase-filter").value,
    $("view").value,
    $("repository").value,
    $("project").value,
    groupBy,
    viewId,
    Math.floor(Date.now() / 60000),
  ].join("|");
  $("back-home").setAttribute("aria-current", state.selected && !state.dispatchDock?.active ? "false" : "page");
  const projects = new Set(threads.map(t => t.project_id).filter(Boolean)).size;
  const stopped = (state.viewThreads || []).filter(t => t.wake_pause_kind === "stop" && t.attention !== "archived").length;
  $("release-stops-open").hidden = !stopped;
  $("release-stops-open").textContent = stopped + " stopped…";
  $("release-stops-open").title = "Release " + stopped + (stopped === 1 ? " stopped conversation" : " stopped conversations");
  $("release-stops-open").ariaLabel = $("release-stops-open").title;
  $("results-count").textContent = threads.length + (threads.length === 1 ? " thread" : " threads") +
    (projects || state.overviewLayout?.mode !== "list" ? " · " + projects + (projects === 1 ? " group" : " groups") : "") +
    (upcoming.length ? " · " + upcoming.length + (upcoming.length === 1 ? " scheduled prompt" : " scheduled prompts") : "");
  if (signature === state.listSignature) { if (state.overviewLayout) renderOverviewLayout(threads, upcoming, workingThreads, listSearch); renderStatus(); state.dispatchDock?.flush(); return; }
  state.listSignature = signature;
  const activeEl = typeof document !== "undefined" ? document.activeElement : null;
  const focused = activeEl?.dataset?.thread;
  const focusAction = activeEl?.dataset?.action;
  const focusGroup = activeEl?.closest?.("[data-group]")?.dataset.group;
  const inSidebar = Boolean(activeEl?.closest?.("#sessions"));
  const welcomeScrollTop = $("welcome").scrollTop, welcomeScrollLeft = $("welcome").scrollLeft;
  const sidebarScrollTop = $("sessions").scrollTop, sidebarScrollLeft = $("sessions").scrollLeft;
  $("sessions").replaceChildren(); $("overview").replaceChildren();
  const agentTree = agentThreadTree(threads);
  const activity = new Map();
  agentTree.activity = thread => {
    if (!activity.has(thread)) activity.set(thread, threadViews.sidebarActivity(thread, agentTree.children, state.agentTreeController?.tree));
    return activity.get(thread);
  };
  const priorSidebar = state.sidebarCards || new Map();
  state.sidebarCards = new Map();
  function sidebarCard(thread, group) {
    if (!agentTree.children || agentTree.children.has(thread.thread_id) || agentTree.activity(thread).hasChildren ||
        thread.created_by_thread_id ||
        thread.forked_from || thread.forked_sessions?.length || thread.attention_items?.length)
      return agentThreadCard(thread, agentTree, true);
    const key = group + ":" + thread.thread_id;
    const revision = [thread.updated_at, thread.title, thread.status, thread.response_state, thread.unread_result,
      thread.needs_attention, thread.snoozed_until, thread.pinned, thread.quiet, state.selected === thread.thread_id,
      agentTree.activity(thread).request, agentTree.activity(thread).mark, threadGrouping.status(thread).label].join("|");
    const previous = priorSidebar.get(key);
    const card = previous?.revision === revision ? previous : {revision, node: agentThreadCard(thread, agentTree, true)};
    state.sidebarCards.set(key, card);
    return card.node;
  }
  const groups = threadGrouping.groupThreads(agentTree.roots);
  const filtered = Boolean(query || $("phase-filter").value || ["attention", "completed"].includes($("view").value) || $("repository").value || $("project").value);
  const expansion = state.sidebarExpansion ||= new Map();
  const selectionChanged = state.sidebarSelection !== state.selected;
  state.sidebarSelection = state.selected;
  if (selectionChanged) state.sidebarFoldedSelection = new Set();
  function addSidebarGroup(key, label, sidebarItems) {
    if (!sidebarItems.length) return;
    const section = node("details", null, "thread-group " + key), heading = groupHeading(label, "summary");
    const disclosureKey = JSON.stringify([viewId, groupBy, key]);
    const defaultOpen = filtered || groupBy !== "phase" || archived || key === "later";
    section.setAttribute("aria-label", label);
    section.dataset.group = key;
    const total = node("span", null, "sidebar-total");
    const marks = new Set(sidebarItems.map(thread => agentTree.activity(thread).mark));
    if (marks.has("failed")) total.append(sidebarMark("failed", "Failed"));
    else if (marks.has("request")) total.append(sidebarMark("request", "Needs attention"));
    else if (marks.has("working")) total.append(sidebarMark("working", "Working"));
    total.append(node("span", String(sidebarItems.length)));
    heading.append(total);
    section.append(heading);
    for (const thread of sidebarItems) section.append(sidebarCard(thread, key));
    // Reveal a new selection, but let the user fold it again while updates arrive.
    const selected = state.selected && section.querySelector?.('[aria-current="true"]');
    const reveal = selected && !state.sidebarFoldedSelection?.has(disclosureKey);
    section.open = Boolean(reveal || (expansion.get(disclosureKey) ?? defaultOpen));
    let opened = section.open;
    section.ontoggle = () => {
      if (!section.isConnected || section.open === opened) return;
      opened = section.open;
      expansion.set(disclosureKey, opened);
      if (selected) (state.sidebarFoldedSelection ||= new Set()).add(disclosureKey);
    };
    $("sessions").append(section);
    if (focusGroup === key && !focused && inSidebar) heading.focus({preventScroll: true});
  }
  state.schedules?.renderUpcoming($("overview"), upcoming);
  if (groupBy === "domain") {
    for (const group of threadOrganization.groupThreads(agentTree.roots, "domain")) {
      const ordered = [...group.threads].sort((a, b) => threadGrouping.activityAt(b) - threadGrouping.activityAt(a) || a.thread_id.localeCompare(b.thread_id));
      addSidebarGroup(group.key, group.label, ordered);
    }
  } else if (archived) {
    addSidebarGroup("closed", "Closed", groups.closed);
  } else if ($("view").value === "later") {
    addSidebarGroup("later", "Later", groups.later);
  } else {
    const pins = groupBy === "phase" ? threadViews.sidebarPins(threads, agentTree.parents) : [];
    const organized = groupBy === "phase" ? groups.phases : threadOrganization.groupThreads(groups.phases.flatMap(group => group.threads), groupBy);
    // Include pinned agents and requests, in the same order as the Inbox.
    if (pins.length) {
      const shortcuts = node("div", null, "sidebar-shortcuts");
      shortcuts.setAttribute("role", "group");
      shortcuts.setAttribute("aria-label", "Pinned threads");
      for (const thread of pins) shortcuts.append(sidebarCard(thread, "shortcut"));
      $("sessions").append(shortcuts);
    }
    // Keep requests reachable in the existing stakes-first Attention group, too.
    addSidebarGroup("priority", "Attention", groups.priority);
    const pinnedThreads = new Set(pins);
    for (const group of organized) {
      addSidebarGroup(group.key, group.label, group.threads.filter(t => !pinnedThreads.has(t)));
    }
  }
  if (!threads.length && !upcoming.length) {
    $("sessions").append(node("p", filtered ? "No matching threads" : "Nothing here yet", "empty"));
  }
  $("welcome").scrollTop = welcomeScrollTop; $("welcome").scrollLeft = welcomeScrollLeft;
  $("sessions").scrollTop = sidebarScrollTop; $("sessions").scrollLeft = sidebarScrollLeft;
  if (selectionChanged && state.selected) $("sessions").querySelector?.('[aria-current="true"]')?.scrollIntoView({block: "nearest"});
  state.dispatchDock?.flush();
  if (focused && inSidebar) {
    const candidates = [...$("sessions").querySelectorAll("[data-thread]")].filter(el => el.dataset.thread === focused && el.dataset.action === focusAction);
    const target = candidates.find(el => el.closest("[data-group]")?.dataset.group === focusGroup) || candidates[0];
    target?.focus({preventScroll: true});
  }
  renderStatus();
  if (state.overviewLayout) renderOverviewLayout(threads, upcoming, workingThreads, listSearch);
  globalThis.threadHover?.refresh();
}
function renderOverviewLayout(threads, upcoming = [], workingThreads = threads, listSearch = null) {
  const host = $("atlas-overview");
  if (!host) return;
  const mode = state.overviewLayout?.mode || "list";
  const atlas = mode === "atlas";
  const workingSet = mode === "working-set", workingHost = $("working-set-overview");
  const list = !atlas && !workingSet, listHost = $("thread-list-overview");
  // Scheduled prompts remain available above every overview representation.
  $("overview").hidden = !upcoming.length;
  $("overview").classList.toggle("atlas-schedules-only", true);
  if (listHost) listHost.hidden = !list;
  if (list && listHost && !$("welcome").hidden) {
    state.threadList ||= WorkingSet.createList({document,
      onOpen: id => action(() => select(id)),
      onRespond: thread => action(() => respondFromList(thread)),
      onShowAgents: id => action(() => state.agentTreeController.open(id)),
      onDismiss: thread => action(() => markThreadHandled(thread)),
      onRead: thread => action(() => markThreadRead(thread)),
      onClose: thread => action(() => toggleThreadClosed(thread)),
      onMenu: (thread, anchor, event, response) => state.threadActions.showMenu(anchor, thread.title, threadMenuItems(thread, {inbox: true, response}), event, {list: true})});
    const view = savedViews?.activeId || "all";
    state.threadList.render(workingThreads, listHost, {workspace: state.projectCwd || "all", view,
      selectedGroup: view.startsWith("group-") ? view.slice(6) : view === "all" ? null : undefined,
      placement: $("view").value, revision: state.listSignature,
      search: listSearch?.listResult,
      retrySearch: () => listSearch.retryList(),
      editSearch: clear => {
        const input = $("search");
        if (clear) { input.value = ""; filtersChanged(); }
        input.focus();
        input.select();
      },
      distinguishNotifications: state.config?.notificationPreferences?.distinguish_standing, agentTree: state.agentTreeController?.tree, emptyState: overviewEmptyState,
      agentRevision: state.agentTreeController?.revision, foldFamilies: !!state.mobileChat?.matches});
  }
  host.hidden = !atlas;
  if (workingHost) workingHost.hidden = !workingSet;
  if (workingSet && workingHost && !$("welcome").hidden) {
    const snapshotFocusClose = thread => ({
      id: thread?.thread_id || null,
      expectedOp: WorkingSet.closeOperation(thread),
      expectedNav: state.navigationRevision,
      expectedSelected: state.selected,
      expectedWorkspace: state.projectCwd || "all",
      expectedPlacement: $("view").value,
      expectedContext: state.workingSet?.contextKey?.(),
    });
    const makeFocusCloseValidator = snapshot => {
      let notified = false;
      return () => {
        const {id, expectedOp, expectedNav, expectedSelected, expectedWorkspace, expectedPlacement, expectedContext} = snapshot;
        const reject = reason => {
          if (!notified) { notified = true; state.threadActions?.notify("close-stale:" + id, reason); }
          return null;
        };
        if (!id || !expectedOp) return null;
        if (state.overviewLayout?.mode !== "working-set" || $("welcome").hidden ||
            state.navigationRevision !== expectedNav || state.selected !== expectedSelected ||
            (state.projectCwd || "all") !== expectedWorkspace || $("view").value !== expectedPlacement ||
            state.workingSet?.contextKey?.() !== expectedContext) {
          return reject("Conversation view changed; close cancelled.");
        }
        if (state.closing.has(id) || state.pendingCloses?.has(id)) return null;
        const focusThread = state.workingSet?.currentThread?.(id);
        const sessionThread = (state.sessions || []).find(item => item.thread_id === id);
        if (!focusThread || !sessionThread) return reject("Conversation is no longer in this view.");
        const currentOp = WorkingSet.closeOperation(sessionThread);
        if (!currentOp) return reject("Conversation is already closed.");
        if (currentOp !== expectedOp) {
          return reject(currentOp === "stop-and-close"
            ? "Conversation started running; choose Stop and close to interrupt and close it."
            : "Conversation status changed; choose Close thread to confirm.");
        }
        return sessionThread;
      };
    };
    state.workingSet ||= WorkingSet.create({document, window, storage: state.overviewPreferences,
      isActive: () => state.overviewLayout?.mode === "working-set" && !$("welcome").hidden,
      renderCard: (thread, needsReply) => {
        const card = threadCard({...thread, attention_target_thread_id: null, can_handle_response: false}, false, needsReply);
        const close = card.querySelector?.('[data-action="close"]');
        if (close) {
          const cardSnapshot = snapshotFocusClose(thread);
          close.onclick = event => {
            event.stopPropagation();
            const resolveTarget = makeFocusCloseValidator(cardSnapshot);
            action(() => toggleThreadClosed(thread, () => {}, {resolveTarget}), close);
          };
        }
        const more = card.querySelector?.('[data-action="more"]');
        if (more) {
          more.onclick = event => {
            const live = state.workingSet?.currentThread?.(thread.thread_id);
            const session = (state.sessions || []).find(item => item.thread_id === thread.thread_id);
            const current = live && session ? session : null;
            if (!current || current.attention === "archived") {
              event.stopPropagation();
              state.threadActions?.notify("close-stale:" + thread.thread_id, "Conversation is no longer in this view.");
              return;
            }
            const menuSnapshot = snapshotFocusClose(current);
            state.threadActions.showMenu(more, current.title, threadMenuItems(current, {
              includeClose: true,
              onClose: () => toggleThreadClosed(current, () => {}, {resolveTarget: makeFocusCloseValidator(menuSnapshot)}),
            }), event);
          };
        }
        return card;
      },
      onOpen: id => action(() => select(id)),
      onGroupChange: id => action(() => savedViews.openGroup(id)),
      onDismiss: thread => action(() => markThreadHandled(thread)),
      onRead: thread => action(() => markThreadRead(thread))});
    const view = savedViews?.activeId || "all";
    state.workingSet.render(workingThreads, workingHost, {workspace: state.projectCwd || "all", view,
      selectedGroup: view.startsWith("group-") ? view.slice(6) : view === "all" ? null : undefined,
      groupName: savedViews?.current?.()?.name,
      placement: $("view").value, revision: state.listSignature, emptyState: overviewEmptyState});
  }
  if (!atlas || $("welcome").hidden) return;
  state.atlas ||= LiveAtlas.create({document, window, storage: state.overviewPreferences,
    onOpen: id => action(() => select(id)), emptyState: overviewEmptyState});
  state.atlas.render(threads, host, {workspace: state.projectCwd || "all"});
}
// An overview with nothing open states that plainly, offers a new conversation
// or Send work, and leads to closed history when this project has any.
function overviewEmptyState() {
  const query = ($("search")?.value || "").trim();
  const filtered = Boolean(query || $("phase-filter")?.value || $("repository")?.value || $("project")?.value);
  const view = savedViews?.current?.();
  const scope = (view?.kind === "group" && view.name) || state.folders?.selected?.name ||
    (state.projectCwd || "").split("/").filter(Boolean).pop() || "";
  const root = node("section", null, "overview-empty");
  // An empty view can still have open conversations elsewhere in the inventory.
  const chooser = $("folder-welcome");
  const choosingProject = chooser?.hidden === false && !state.folders?.selected;
  const emptyWorkspace = choosingProject && !state.projectCwd &&
    view?.id === "all" && $("view").value === "active" && state.viewThreads?.length === 0;
  const heading = filtered ? "No conversations match these filters" : scope ? "Nothing open in " + scope :
    emptyWorkspace ? "No open conversations" : "Nothing open";
  const title = node("h2", heading, "overview-empty-title");
  title.id = "overview-empty-title-" + (++overviewEmptyState.sequence);
  root.setAttribute("aria-labelledby", title.id);
  const actions = node("div", null, "overview-empty-actions");
  const start = node("button", "New session", "primary"); start.type = "button";
  start.onclick = () => action(newSession);
  actions.append(start);
  const sendWork = $("send-work-mobile-open");
  if (sendWork?.onclick) {
    const send = node("button", null, choosingProject ? "send-work-project" : "quiet");
    send.type = "button";
    if (choosingProject) {
      send.append(node("span", "Choose a project"), node("span", "to send work"));
      send.setAttribute("aria-controls", chooser.id);
      send.onclick = () => {
        // Navigate only. Selection never queues a command or opens the palette.
        const target = chooser.querySelector(".folder-welcome-project") || $("welcome-folder");
        target.focus({preventScroll: true});
        target.scrollIntoView({block: "center"});
      };
    } else {
      send.textContent = "Send work";
      send.onclick = () => sendWork.onclick();
    }
    actions.append(send);
  }
  const closed = closedOverviewCount();
  if (closed > 0) {
    const show = node("button", "Show " + closed + " closed", "quiet"); show.type = "button";
    show.setAttribute("aria-label", "Show " + closed + " closed " + (closed === 1 ? "conversation" : "conversations"));
    show.onclick = () => $("show-closed").onclick();
    actions.append(show);
  }
  root.append(title, actions);
  return root;
}
overviewEmptyState.sequence = 0;
const CLOSED_COUNT_REFRESH_MS = 60000;
// Closed threads load only for the Closed placement; an empty overview reads
// their count once a minute at most, then repaints the statement in place.
function closedOverviewCount() {
  const key = state.folders?.selected?.id || state.projectCwd || "all";
  const counts = state.closedOverviewCounts ||= new Map(), cached = counts.get(key);
  if (!cached || !cached.pending && Date.now() - cached.at >= CLOSED_COUNT_REFRESH_MS) {
    counts.set(key, {count: cached?.count ?? 0, at: cached?.at ?? 0, pending: true});
    api("threads?archived=true", undefined, {priority: "low"}).then(result => {
      const count = threadsInProject(result?.data || []).length;
      counts.set(key, {count, at: Date.now()});
      if (count !== (cached?.count ?? 0)) for (const old of document.querySelectorAll(".overview-empty")) old.replaceWith(overviewEmptyState());
    }).catch(() => counts.set(key, {count: cached?.count ?? 0, at: Date.now()}));
  }
  return counts.get(key).count;
}
function upcomingSchedules(query) {
  if ($("view").value !== "later") return [];
  return state.schedules?.upcoming({matches: item => {
    const thread = state.sessions.find(thread => thread.thread_id === item.target_thread_id);
    const context = thread || {...item.settings, cwd: item.cwd};
    return inProject(context, state.folders?.selected?.id) && threadViews.matches(
      {...context, attention: "later", title: [thread?.title, item.message, item.cwd].filter(Boolean).join(" ")},
      {show: "later", phase: $("phase-filter").value, project: $("project").value,
        repository: $("repository").value, search: query});
  }}) || [];
}
function supervisorOf(thread) {
  if (Object.hasOwn(thread, "supervisor_thread_id")) return thread.supervisor_thread_id;
  return thread.creation_mode === "orchestration" ? thread.created_by_thread_id : null;
}
function sidebarMark(mark, label) {
  const dot = node("span", "", "sidebar-mark");
  dot.dataset.mark = mark;
  dot.setAttribute("role", "img");
  dot.setAttribute("aria-label", label);
  return dot;
}
function agentThreadTree(threads) {
  // Filter first: a hidden, closed, or differently placed creator must never
  // swallow a matching child. Keep the original records and counts untouched.
  const visible = new Map(threads.map(thread => [thread.thread_id, thread]));
  const parents = new Map(), children = new Map();
  for (const thread of threads) {
    // Group under the current supervisor. Without a transfer that is an
    // explicit orchestration creator; dispatch provenance alone never groups.
    const supervisor = supervisorOf(thread);
    if (!supervisor) continue;
    const parent = visible.get(supervisor);
    if (!parent || parent.attention !== thread.attention) continue;
    const seen = new Set([thread.thread_id]);
    let ancestor = parent;
    while (ancestor && !seen.has(ancestor.thread_id)) {
      seen.add(ancestor.thread_id);
      ancestor = visible.get(supervisorOf(ancestor));
    }
    if (ancestor) continue; // Defensive against malformed historical cycles.
    parents.set(thread.thread_id, parent.thread_id);
    if (!children.has(parent.thread_id)) children.set(parent.thread_id, []);
    children.get(parent.thread_id).push(thread);
  }
  for (const items of children.values()) items.sort((a, b) =>
    (a.created_at || 0) - (b.created_at || 0) || a.thread_id.localeCompare(b.thread_id));
  // An agent row needs the user by the same rule as its tab dot and tree badge, which honors dismissal.
  const requiresInput = thread => threadViews.needsAction(thread);
  return {children, parents, requiresInput,
    // Use the badge's attention predicate: unread findings and replies need
    // their own card even when their creator has nothing in Attention.
    roots: threads.filter(thread => !visible.has(thread.attention_grouped_under) &&
      (!parents.has(thread.thread_id) || threadGrouping.awaitsUser(thread)))};
}
function agentThreadCard(thread, tree, compact = false, inAttention = false) {
  const card = threadCard(thread, compact, inAttention, compact && tree.activity(thread));
  const children = tree.children.get(thread.thread_id) || [];
  const familyCount = compact ? state.agentTreeController?.childCount(thread.thread_id) || 0 : 0;
  const forks = compact && (thread.forked_from || thread.forked_sessions?.length);
  const needs = thread.attention_items || [];
  if (!children.length && !familyCount && !thread.created_by_thread_id && !forks && !needs.length) return card;
  const group = node("div", null, "agent-thread-group" + (compact ? " compact-agent-group" : ""));
  group.append(card);
  if (needs.length) {
    const list = node("ul", null, "agent-rows");
    for (const need of needs) {
      const item = node("li"), link = node("button", need.title + " · " + need.action, "agent-row needs-attention");
      link.type = "button"; link.dataset.thread = need.thread_id;
      link.onclick = () => action(() => select(need.thread_id));
      item.append(link); list.append(item);
    }
    group.append(list);
  }
  if (forks) group.append(forkLinks(thread));
  if (thread.created_by_thread_id && compact) {
    const creator = thread.created_by;
    const origin = node("button", "Created by " + (creator?.title || "another agent"), "agent-origin");
    origin.type = "button";
    origin.disabled = !creator?.available;
    origin.title = origin.textContent;
    origin.dataset.thread = thread.created_by_thread_id;
    origin.dataset.action = "creator";
    origin.onclick = () => action(() => select(thread.created_by_thread_id));
    group.append(origin);
  }
  if (children.length || familyCount) group.append(agentThreadChildren(thread, tree, compact));
  return group;
}
function agentThreadChildren(parent, tree, compact) {
  const children = tree.children.get(parent.thread_id) || [];
  const scoped = [...children];
  for (let i = 0; i < scoped.length; i++) scoped.push(...tree.children.get(scoped[i].thread_id) || []);
  const familyCount = compact && state.agentTreeController ? state.agentTreeController.childCount(parent.thread_id) : scoped.length;
  const outsideScope = familyCount > scoped.length;
  // App agents and a provider's own subagents are counted apart.
  const familyLabel = (compact && state.agentTreeController?.familyLabel?.(parent.thread_id)) || threadGrouping.familyLabel(outsideScope ? Array(familyCount).fill({}) : scoped);
  const details = node(outsideScope ? "div" : "details", null, "agent-children");
  const expansion = state.agentExpansion ||= new Map();
  const key = (compact ? "sidebar:" + state.projectCwd + ":" : "overview:") + (savedViews?.activeId || "all") + ":" + parent.thread_id;
  const shortcut = compact && parent.pinned;
  const selected = compact && scoped.some(child => child.thread_id === state.selected);
  details.open = (selected && !state.sidebarFoldedSelection?.has(key)) || (expansion.get(key) ?? !shortcut);
  let opened = details.open;
  details.ontoggle = () => {
    if (!details.isConnected || opened === details.open) return;
    opened = details.open;
    expansion.set(key, opened);
    if (selected) (state.sidebarFoldedSelection ||= new Set()).add(key);
  };
  const family = compact ? tree.activity(parent) : WorkingSet.familyActivity(scoped);
  const working = family.working;
  const unread = children.filter(thread => thread.unread_result && threadGrouping.status(thread).key !== "running").length;
  const summary = node(outsideScope ? "button" : "summary", null, "agent-children-toggle" + (outsideScope ? " agent-origin" : ""));
  if (outsideScope) {
    summary.type = "button";
    summary.textContent = familyLabel;
    summary.onclick = () => action(() => state.agentTreeController.open(parent.thread_id));
  }
  if (shortcut && !outsideScope) summary.append(node("span", familyLabel));
  const counts = [!shortcut && family.condition === "approval" ? family.total + " needs you" : family.label].filter(Boolean);
  if (counts.length) summary.append(node("span", counts.join(" · "), "agent-counts"));
  summary.dataset.thread = parent.thread_id;
  summary.dataset.action = "agents";
  const description = [familyLabel, working && working + " working", ...counts, unread && unread + " unread"].filter(Boolean);
  summary.setAttribute("aria-label", "Agents created by " + parent.title + " · " + description.join(" · "));
  summary.title = "Agents created by " + parent.title;
  details.append(summary);
  const list = node("ul", null, "agent-rows");
  for (const child of children) {
    const item = node("li"), needs = tree.requiresInput(child);
    // A dismissed request keeps its saved reason; without a current need it reads as the agent's phase.
    const raw = threadGrouping.status(child), status = raw.key === "waiting" && !needs ? {key: "idle", label: threadGrouping.phaseLabel(child)} : raw;
    const button = node("button", null, "agent-row" + (status.key === "running" ? " working" : "") + (needs ? " needs-attention" : "") + (status.key !== "running" && child.unread_result ? " response-unread" : ""));
    button.type = "button";
    button.dataset.thread = child.thread_id;
    button.setAttribute("aria-current", state.selected === child.thread_id ? "true" : "false");
    button.title = child.checkpoint?.summary || child.title;
    if (status.key !== "running" && child.turn_completion && child.turn_completion.status !== "interrupted") {
      button.setAttribute("aria-description", child.unread_result ? "Unread response" : "Read response");
    }
    button.append(node("span", child.title, "agent-row-title"));
    const phase = threadGrouping.phaseLabel(child);
    const provider = child.client === "codex" ? "Codex" : child.client === "claude" ? "Claude Code"
      : child.client === "muse" ? "Muse Code" : child.client === "kimi" ? "Kimi" : child.client === "antigravity" ? "Antigravity" : "Unknown provider";
    const logoLabel = child.client === "codex" ? "OpenAI · Codex" : child.client === "claude" ? "Anthropic · Claude Code" : child.client === "muse" ? "Meta · Muse Code" : child.client === "kimi" ? "Moonshot · Kimi Code" : "Google · Antigravity";
    const logo = globalThis.providerLogo?.(child.client, logoLabel);
    // A provider's own subagent has no phase of its own; the row names what it is.
    const labels = [!logo && provider, child.native_subagent ? "Subagent" : phase, status.key !== "running" && status.label !== phase && status.label,
      child.cwd && (child.cwd.split("/").filter(Boolean).pop() || "/")].filter(Boolean);
    const metadata = node("span", labels.join(" · "), "agent-row-status");
    if (child.cwd) metadata.title = "Working folder: " + child.cwd;
    if (logo) metadata.replaceChildren(logo, node("span", labels.join(" · ")));
    button.append(metadata);
    if (status.key === "running") button.append(node("span", status.label, "sr-only"));
    button.onclick = () => action(() => select(child.thread_id));
    item.append(button);
    if (!compact) {
      const peek = node("button", "Peek", "quiet agent-peek");
      peek.type = "button"; peek.dataset.thread = child.thread_id; peek.dataset.action = "peek";
      peek.setAttribute("aria-label", "Peek · " + child.title);
      peek.onclick = event => { event.stopPropagation(); globalThis.threadHover?.open(peek, child.thread_id, {thread: child}); };
      item.append(peek);
    }
    if (tree.children.has(child.thread_id)) item.append(agentThreadChildren(child, tree, compact));
    list.append(item);
  }
  details.append(list);
  return details;
}
function conversationEntry(id) {
  const cache = state.conversations ||= new Map();
  const position = state.conversationPositions?.get(id);
  const entry = cache.get(id) || {detail: null, nodes: null, scroll: position?.scroll || 0,
    following: position?.following ?? true, revision: 0, pending: null, sidecars: null};
  cache.delete(id); cache.set(id, entry);
  const maxCached = state.maxCachedConversations ?? (typeof MAX_CACHED_CONVERSATIONS === "number" ? MAX_CACHED_CONVERSATIONS : 64);
  while (cache.size > maxCached) {
    const expired = [...cache.keys()].find(key => key !== state.selected);
    if (!expired) break;
    cache.delete(expired);
    state.outgoing?.release?.(expired);
  }
  // Rendered transcripts (with their decoded images) are far larger than the
  // conversations they display. Only the most recently viewed keep theirs for
  // an instant switch; the others render again from their retained copies.
  const maxRendered = state.maxRenderedConversations ?? (typeof MAX_RENDERED_CONVERSATIONS === "number" ? MAX_RENDERED_CONVERSATIONS : 8);
  let rendered = 0;
  for (const [key, cached] of [...cache].reverse()) {
    if (!cached.nodes || key === state.selected) continue;
    if (++rendered > maxRendered) cached.nodes = null;
  }
  return entry;
}
function retainConversation() {
  if (!state.selected || !state.detail || isSessionDraft()) return;
  if (state.titleEdit) saveTitleEdit({focus: false}).catch(showError);
  const entry = conversationEntry(state.selected);
  entry.detail = state.detail;
  globalThis.OpenUIThread?.detach?.($("timeline"));
  // A streamed update may be waiting for its paint. Do not retain older DOM
  // beside the newer model and later mistake it for an up-to-date transcript.
  entry.nodes = state.timelineRender?.id === state.selected || state.responseActions?.pending || state.timelineStale
    ? null : [...$("timeline").childNodes].filter(item => !item.matches?.(".ask-timeline-marker, .ask-timeline-unplaced"));
  if (!globalThis.OpenUIThread?.detach && entry.nodes?.some(item => item.dataset?.openuiKey)) entry.nodes = null;
  entry.scroll = state.timelineScroll?.position() ?? $("timeline").scrollTop;
  entry.following = state.timelineScroll?.following ?? true;
  (state.conversationPositions ||= new Map()).set(state.selected, {scroll: entry.scroll, following: entry.following});
}
function sameConversation(first, second) {
  if (!first || !second) return false;
  if (first.transferReadSource !== second.transferReadSource) return false;
  if (Boolean(first.thread?.historyUnavailable) !== Boolean(second.thread?.historyUnavailable)) return false;
  if (first.work_thread?.browser_session !== second.work_thread?.browser_session ||
      first.work_thread?.client !== second.work_thread?.client) return false;
  if (JSON.stringify([first.work_thread?.forked_from, first.work_thread?.forked_from_turn_id, first.work_thread?.forked_sessions]) !==
      JSON.stringify([second.work_thread?.forked_from, second.work_thread?.forked_from_turn_id, second.work_thread?.forked_sessions])) return false;
  if (JSON.stringify(first.acceptedMessages || []) !== JSON.stringify(second.acceptedMessages || [])) return false;
  if (JSON.stringify(first.coordinationMessages || []) !== JSON.stringify(second.coordinationMessages || [])) return false;
  if (JSON.stringify(first.dispatchRequests || []) !== JSON.stringify(second.dispatchRequests || [])) return false;
  if (JSON.stringify(first.reviews || []) !== JSON.stringify(second.reviews || [])) return false;
  const aTurns = first.thread?.turns || [], bTurns = second.thread?.turns || [];
  if (aTurns.length !== bTurns.length || (first.thread?.earlierTurns || 0) !== (second.thread?.earlierTurns || 0)) return false;
  const fingerprint = turn => {
    if (!turn) return "";
    const items = turn.items || [];
    let parts = (turn.id || "") + ":" + (turn.status || "") + ":" + (turn.error?.message || "") + ":" + items.length;
    for (let i = 0; i < items.length; i++) {
      const item = items[i];
      parts += ";" + (item.id || i) + ":" + (item.type || "") + ":" + (item.status || "") + ":" +
        (item.text ? item.text.length + ":" + item.text.slice(-24) : "") + ":" +
        (item.aggregatedOutput ? item.aggregatedOutput.length : "") + ":" + (item.outputRetention?.characters ?? "") + ":" +
        (item.abridged ? "1" : "0") + ":" + (item.content?.length || 0) + ":" +
        (item.type === "deferredTurnWork" ? (item.toolCallCount ?? "") + "." + (item.workItemCount ?? "") + "." + (item.unknownToolCount ?? "") : "");
      // A saved image can change representation (inline data or route) between reads.
      if (item.type === "userMessage") for (const part of item.content || []) if (part?.type === "image" && typeof part.url === "string")
        parts += ":" + (part.url.startsWith("data:") ? part.url.length + "@" + part.url.slice(-24) : part.url);
    }
    return parts;
  };
  for (let i = 0; i < aTurns.length; i++) {
    if (fingerprint(aTurns[i]) !== fingerprint(bTurns[i])) return false;
  }
  return true;
}
async function select(id, {rollUp = false, dock = false, focus = true, stayInProject = false, refreshInventory = true, tabId = null, skipInitialRefresh = false} = {}) {
  const belongsInCurrentWorkspace = thread => !thread || !state.folders?.selected || inProject(thread, state.folders.selected.id);
  const activitySource = state.paneMode || globalThis.agentCoordPanes?.active ? "programmatic" : state.activity?.source();
  const previousTab = state.threadTabs?.selected;
  state.projectScratchpad?.hideTab();
  state.navigationRevision = (state.navigationRevision || 0) + 1;
  state.threadActions?.closeMenu?.();
  state.mobileChat?.close();
  if (id === "new-session") return newSession();
  if ((!tabId || tabId === id) && !state.paneMode && !state.conversationWindow) {
    const known = state.sessions?.find(thread => thread.thread_id === id) || state.conversations?.get(id)?.detail?.work_thread;
    const inCurrent = !known || belongsInCurrentWorkspace(known);
    const knownProject = state.workspaceProjects?.find(project => project.id === known?.workspace_project_id);
    const cwd = knownProject?.default_cwd;
    if (!inCurrent && stayInProject) return;
    if (!inCurrent && cwd && (knownProject?.id ? knownProject.id !== state.folders?.selected?.id : cwd !== state.folders?.selected?.cwd)
        && typeof openProjectDirectory === "function") {
      await openProjectDirectory(cwd, {preserveRollUp: rollUp, forConversation: true, projectId: knownProject?.id || null});
    }
  }
  $("conversation").classList.remove("session-draft");
  if (!rollUp) state.rollUp?.stop();
  if (dock && globalThis.agentCoordPanes?.active) globalThis.agentCoordPanes.leave();
  if (dock) state.dispatchWorkspace?.hide();
  if (globalThis.agentCoordPanes?.active) { await globalThis.agentCoordPanes.openThread(id); return; }
  if (state.paneMode && state.selected && state.selected !== id) { await window.parent.agentCoordPanes.openThread(id); return; }
  savedViews?.remember();
  setNavigation(false);
  if (state.selected) {
    if (typeof persistentConversationCache !== "undefined") persistentConversationCache.saveDraft(state.selected, $("message").value);
    else state.drafts.set(state.selected, $("message").value);
  }
  retainConversation();
  // "Send quietly" applies to the next message in the conversation where it
  // was chosen; renderStatus shows the cleared choice.
  if (state.selected !== id) state.quietNext = false;
  state.selected = id;
  state.updateSubmissions?.select(id);
  if (!state.paneMode) state.activity?.select(id, activitySource);
  state.scratchpad?.select(id);
  if (dock) state.threadTabs?.suspend();
  else if (!tabId || !state.threadTabs?.selectConversation?.(tabId, id)) {
    const target = state.sessions?.find(thread => thread.thread_id === id)
      || state.conversations?.get(id)?.detail?.work_thread || {thread_id: id, title: "Conversation"};
    const rootId = state.agentTreeController?.tree?.root?.(id);
    const rootThread = rootId && rootId !== id
      ? (state.sessions?.find(thread => thread.thread_id === rootId) || state.agentTreeController?.tree?.nodes?.get(rootId) || null)
      : null;
    if (rootThread) state.threadTabs?.open(target, {rootThread});
    else state.threadTabs?.open(target);
  }
  state.dispatchDock?.hide();
  if (dock) {
    setChatExpanded(false);
    state.dispatchDock.show(id, state.folders.selected.cwd);
    state.dispatchDock.remember(state.folders.selected.cwd, {id, hidden: false});
    state.dispatchWorkspace?.show(id, state.folders.selected.cwd);
  }
  $("message").value = state.drafts.get(id) || "";
  const cached = conversationEntry(id);
  if (!cached.detail && typeof persistentConversationCache !== "undefined" && globalThis.indexedDB) {
    const persisted = await persistentConversationCache.loadDetail(id);
    if (state.selected !== id) return;
    if (persisted && !cached.detail) cached.detail = persisted;
  }
  cached.refreshFailures = 0;
  cached.refreshError = null;
  cached.requestsRefreshing = true;
  notifications?.syncFocus();
  state.detail = cached.detail;
  state.detailRefreshing = !cached.detail;
  state.titleEdit = null;
  state.attachments?.highlight(false);
  renderStatus();
  if (navigation) navigation.remember();
  else history.replaceState(null, "", "#" + encodeURIComponent(id));
  $("welcome").hidden = true;
  $("conversation").hidden = false;
  state.agentTreeController?.bind({preservePanel: !!tabId && tabId === previousTab, dock});
  if (typeof layoutContext === "function") layoutContext();
  $("requests").replaceChildren();
  $("thread-context").hidden = true;
  renderTitle();
  $("page-location").textContent = dock ? "Dispatcher" : "Thread";
  delete $("requests").dataset.signature;
  if (cached.detail) {
    renderThread();
    if (cached.nodes) {
      if (state.timelineThread !== id) {
        $("timeline").replaceChildren(...cached.nodes);
        state.timelineScroll?.afterRender(cached.following);
      }
      // Back disposes interactive frames even when the transcript nodes stay
      // in place. Reopening that same conversation must remount them too.
      globalThis.OpenUIThread?.restore?.($("timeline"), {
        thread: id,
        theme: document.documentElement?.dataset.theme || "light",
        disabled: !cached.detail?.work_thread?.browser_session || cached.detail.work_thread.attention === "archived" || state.closing?.has(id),
        onAction: text => sendOpenUIResponse(id, text),
      });
      state.timelineThread = id;
      state.asks?.thread.setTimeline($("timeline"), id);
    } else renderTimeline();
    if (state.timelineScroll) {
      if (cached.following) state.timelineScroll.latest();
      else state.timelineScroll.restore(cached.scroll);
    } else $("timeline").scrollTop = cached.scroll;
    renderQueuedMessages(); renderStatus();
  } else {
    $("timeline").replaceChildren(node("p", "Opening session…", "empty"));
    state.timelineThread = null;
    state.timelineScroll?.reset();
  }
  const restorePosition = !cached.detail && state.conversationPositions?.get(id);
  // Draw the opened conversation before redrawing the overview beside it.
  if (typeof requestAnimationFrame === "function") requestAnimationFrame(() => setTimeout(renderList, 0));
  else renderList();
  let fresh;
  if (skipInitialRefresh && cached.detail) {
    fresh = true;
  } else {
    try {
      fresh = await refreshDetail({markSeen: false});
    } catch (error) {
      if (state.selected !== id) return;
      throw error;
    }
  }
  if (state.selected !== id) return;
  if (restorePosition && !restorePosition.following) {
    if (state.timelineScroll) state.timelineScroll.restore(restorePosition.scroll);
    else $("timeline").scrollTop = restorePosition.scroll;
  }
  // Streamed updates can invalidate the snapshot without changing the provider.
  // Load its controls even when another detail refresh is already scheduled.
  if (state.detail?.work_thread.browser_session && state.detail.transferReadSource !== "saved") loadSessionModels();
  if (state.paneMode) return;
  const displayed = state.detail?.work_thread;
  const displayedProject = state.workspaceProjects?.find(project => project.id === displayed?.workspace_project_id);
  const displayedCwd = displayedProject?.default_cwd;
  if (!skipInitialRefresh && (!tabId || tabId === id) && !state.conversationWindow && state.folders
      && state.folders.selected && !belongsInCurrentWorkspace(displayed)) {
    if (stayInProject) { goHome({restoreDispatcher: false}); return; }
    if (displayedCwd && (displayedProject?.id ? displayedProject.id !== state.folders.selected?.id : displayedCwd !== state.folders.selected?.cwd)
        && typeof openProjectDirectory === "function") {
      await openProjectDirectory(displayedCwd, {preserveRollUp: rollUp, forConversation: true, projectId: displayedProject?.id || null});
      return select(id, {rollUp, dock, focus, refreshInventory, skipInitialRefresh: true});
    }
  }
  if (fresh === false || !displayed) return;
  const checkpoint = displayed.checkpoint?.id || 0, completion = displayed.turn_completion?.id || 0;
  if (!dock && !state.detail?.deferReadAcknowledgment &&
      (checkpoint > (displayed.seen_checkpoint_id || 0) || completion > (displayed.seen_completion_id || 0))) {
    await api(threadPath(id), {seen: true, auto_handle: true, seen_checkpoint_id: checkpoint, seen_completion_id: completion},
      {headers: {Prefer: "return=minimal"}}).catch(showError);
  }
  // The conversation is already displayed. Ancillary failures remain visible,
  // but must not abort startup before navigation and native restoration finish.
  if (refreshInventory) await refreshList().catch(showError);
  if (state.selected !== id || state.threadTabs?.titleEdit) return;
  if (state.detail?.work_thread.browser_session) {
    if (focus) (state.mobileChat?.matches && !dock ? $("timeline") : $("message")).focus({preventScroll: true});
  } else conversationTitleControl().focus({preventScroll: true});
}
// A read that receives nothing for this long has stalled.
const READ_INACTIVITY_LIMIT = 15000;
// A main thread busy rendering delays timers by milliseconds; a deadline this
// late was frozen with its page (iOS suspends hidden pages and their sockets).
const SUSPENDED_TIMER_LATENESS = 5000;
// iOS freezes a hidden page's sockets without completing their requests, so a
// read in flight would otherwise report a timeout when the page returns. Stop
// it quietly instead; returning to the page reads the conversation again.
function suspendConversationReads() {
  for (const entry of state.conversations?.values() || []) {
    const controller = entry.readController;
    if (controller && !controller.signal.aborted) { controller.suspended = true; controller.abort(); }
    clearTimeout(entry.retryTimer); entry.retryTimer = null;
  }
}
// Returning to the page, regaining the network or reconnecting the event stream
// starts recovery afresh: earlier failures and their backoff described a page
// or connection that no longer exists.
function resetConversationRecovery() {
  for (const entry of state.conversations?.values() || []) {
    entry.refreshFailures = 0;
    clearTimeout(entry.retryTimer); entry.retryTimer = null;
  }
}
async function refreshDetail({markSeen = true, background = false} = {}) {
  if (!state.config?.compositeOpen) state.schedules?.refresh({background: true}).catch(showError);
  const id = state.selected;
  if (!id || isSessionDraft()) return;
  const entry = conversationEntry(id);
  if (entry.pending) return entry.pending;
  clearTimeout(entry.retryTimer);
  entry.retryTimer = null;
  entry.pending = (async () => {
    const revision = entry.revision;
    const streamedItems = entry.streamedItems = new Map();
    entry.streamedUsage = false;
    entry.streamedWait = null;
    const attentionRevision = state.attentionMutations?.get(id)?.revision || 0;
    // A hung read must not hold the shared refresh promise (and Send) forever.
    // Only reads use this deadline; a submitted message must never be retried.
    // It measures inactivity: a slow link that keeps delivering bytes finishes,
    // whereas a fixed total deadline restarted every retry from zero bytes.
    // The absolute limit still releases Send from a transfer that never ends.
    // A hidden page is suspended: iOS freezes its sockets and timers. A
    // deadline that fires well after it was due measured that suspension,
    // not a slow server, and the read is retried on return without an error.
    const controller = entry.readController = new AbortController();
    const deadline = delay => {
      const due = Date.now() + delay;
      return setTimeout(() => {
        if (Date.now() - due > SUSPENDED_TIMER_LATENESS) controller.suspended = true;
        controller.abort();
      }, delay);
    };
    let timeout = deadline(READ_INACTIVITY_LIMIT);
    const limit = deadline(120000);
    const progress = () => { clearTimeout(timeout); timeout = deadline(READ_INACTIVITY_LIMIT); };
    const options = {signal: controller.signal, priority: background ? "low" : "auto", progress};
    // Opening transfers the latest turns with shortened tool output. A search
    // result or message link, earlier turns, or full output need everything;
    // the conversation then keeps its complete history while it is cached.
    if (state.searchTarget?.thread === id || state.messageTarget?.thread === id) entry.completeHistory = entry.allTurns = true;
    const sessionOptions = entry.completeHistory ? options : {...options, headers: {"X-Agent-Coord-History-View": "recent"}};
    let work, detail, unmodified = false;
    try {
      if (state.config?.compositeOpen) {
        const viewParam = entry.completeHistory ? "complete" : "recent";
        // Focus, visibility and stream reconnects revalidate the open
        // conversation; an unchanged one returns 304 and is parsed again from
        // the retained text, because the displayed copy changes locally. Retain
        // up to four recent conversations so active tab switches also hit 304.
        const candidate = state.openRevalidation?.id === id ? state.openRevalidation : state.openRevalidations?.get(id);
        const held = candidate?.id === id && candidate.view === viewParam && candidate.detail === entry.detail && entry.detail
          ? candidate : null;
        const entity = held ? {tag: held.tag, text: held.text, metadata: held.metadata} : {text: null};
        const openHeaders = state.schedules && viewParam === "recent"
          ? {...options.headers, "X-Agent-Coord-Schedules-Revision": state.schedules.serverRevision || "defer"}
          : options.headers;
        detail = await api("conversations/" + encodeURIComponent(id) + "/open?view=" + viewParam, undefined,
          openHeaders ? {...options, headers: openHeaders, entity} : {...options, entity});
        unmodified = entity.unmodified === true;
        // persisted: the cache holds exactly this representation, without stream overlays.
        const nextRevalidation = entity.tag ? {id, view: viewParam, tag: entity.tag, text: entity.text, metadata: entity.metadata,
          detail, persisted: unmodified && Boolean(held?.persisted) && !entity.metadataChanged} : null;
        state.openRevalidation = nextRevalidation;
        const revalidationMap = state.openRevalidations ||= new Map();
        revalidationMap.delete(id);
        if (nextRevalidation) {
          revalidationMap.set(id, nextRevalidation);
          while (revalidationMap.size > 4) revalidationMap.delete(revalidationMap.keys().next().value);
        }
        work = detail.work_thread;
        entry.sidecars = detail.sidecars || null;
        if (detail.asks) state.asks?.hydrate?.(detail.asks, {threadId: id, resolved: detail.resolved_asks});
        if (detail.agent_tree) state.agentTreeController?.hydrate?.(id, detail.agent_tree);
        if (Array.isArray(detail.schedules)) {
          state.schedules?.hydrate?.(detail.schedules, detail.schedulesRevision);
        } else {
          if (Array.isArray(detail.threadSchedules)) state.schedules?.hydrateThread?.(id, detail.threadSchedules);
          if (state.schedules && !state.schedules.serverRevision) state.schedules.refresh?.({background: true})?.catch(() => {});
        }
        if (Array.isArray(detail.models) && work?.client) (state.modelCatalogs ||= new Map()).set(work.client, detail.models);
      } else if (state.config?.conversationSnapshotControls) {
        detail = await api(sessionPath(id), undefined, {...sessionOptions,
          headers: {...sessionOptions.headers, "X-Agent-Coord-Thread-Controls": "1"}});
        work = detail.work_thread;
      } else {
        // Older backends expose close status only on the separate thread route.
        const known = entry.detail?.work_thread || state.sessions?.find(thread => thread.thread_id === id);
        const session = known?.browser_session || known?.can_read_history ? api(sessionPath(id), undefined, sessionOptions) : null;
        session?.catch(() => {}); // Observed below, or superseded by the thread read's failure.
        work = await api(threadPath(id), undefined, options);
        if (work.browser_session || work.can_read_history) detail = await (session || api(sessionPath(id), undefined, sessionOptions));
      }
      if (!work.browser_session && !work.can_read_history) {
        const coordinationMessages = detail?.coordinationMessages ?? (await api(threadPath(id) + "/messages", undefined, options)).data;
        detail = {session: {cwd: work.cwd}, thread: {turns: []}, requests: [], running: false, coordinationMessages};
      }
    } catch (error) {
      if (controller.suspended) {
        // Not a failure: the page returning to view reads the conversation again.
        if (id === state.selected) state.backgroundDetailPending = true;
        return false;
      }
      if (controller.signal.aborted) error = new Error("Refreshing this conversation timed out.");
      entry.refreshFailures = (entry.refreshFailures || 0) + 1;
      // A displayed conversation stays readable through one failed background
      // read (a radio handoff or a proxy restart); its retry follows silently,
      // and only a repeated failure is reported.
      const quiet = background && !!entry.detail && entry.refreshFailures === 1;
      entry.refreshError = quiet ? null : error.message || String(error);
      const delay = [1000, 2000, 4000][entry.refreshFailures - 1];
      if (delay && id === state.selected && state.conversations.get(id) === entry) {
        entry.retryTimer = setTimeout(() => {
          entry.retryTimer = null;
          if (id !== state.selected || state.conversations.get(id) !== entry) return;
          return refreshDetail({markSeen}).catch(() => {}); // Persistent inline recovery state.
        }, delay);
      }
      if (quiet) return false;
      throw error;
    } finally {
      clearTimeout(timeout); clearTimeout(limit);
      if (entry.readController === controller) entry.readController = null;
    }
    detail.work_thread ||= work;
    detail.close_when_done = work.close_when_done;
    const validatedThread = detail.work_thread;
    detail.work_thread = reconcileAttentionSnapshot(detail.work_thread, attentionRevision);
    // Pending attention changes and stream events are local overlays, not the validated representation.
    let overlaid = detail.work_thread !== validatedThread;
    const changed = revision !== entry.revision;
    // A background snapshot must not erase newer streamed messages or approvals.
    if (changed && entry.detail) {
      if (id === state.selected) scheduleDetail();
      return false;
    }
    // Retain items changed locally during this read without replaying deltas:
    // the snapshot may already include a delta, so replay would duplicate text.
    for (const [turnId, itemIds] of streamedItems) {
      const live = entry.detail?.thread.turns?.find(turn => turn.id === turnId);
      if (!live) continue;
      overlaid = true;
      const turns = detail.thread.turns ||= [];
      let turn = turns.find(turn => turn.id === turnId);
      if (!turn) { turns.push(live); continue; }
      for (const item of live.items || []) if (itemIds.has(item.id)) {
        const index = turn.items.findIndex(current => current.id === item.id);
        if (index < 0) turn.items.push(item); else turn.items[index] = item;
      }
    }
    if (entry.streamedUsage && entry.detail?.work_thread) { detail.work_thread.usage = entry.detail.work_thread.usage; overlaid = true; }
    // A wait update streamed during this read is newer than the response
    // for the same turn (or the turn the response reports as active).
    const streamedWait = entry.streamedWait, responseWait = detail.work_thread?.execution;
    if (streamedWait && detail.work_thread && (!responseWait?.turn_wait_turn_id ||
        [responseWait.turn_wait_turn_id, detail.activeTurn].includes(streamedWait.turn_wait_turn_id))) {
      detail.work_thread.execution = {...responseWait, ...streamedWait};
      overlaid = true;
    }
    if (entry.hydratedTurns?.size && Array.isArray(detail.thread?.turns)) {
      for (let index = 0; index < detail.thread.turns.length; index++) {
        const currentTurn = detail.thread.turns[index];
        const hydratedTurn = currentTurn?.id && entry.hydratedTurns.get(currentTurn.id);
        if (hydratedTurn && (currentTurn.items || []).some(item => item?.type === "deferredTurnWork")) {
          detail.thread.turns[index] = {...currentTurn, items: hydratedTurn.items};
          overlaid = true;
        }
      }
    }
    if (entry.fullMessageBodies?.size && Array.isArray(detail.coordinationMessages)) {
      for (const msg of detail.coordinationMessages) {
        if (msg?.body_abridged && entry.fullMessageBodies.has(msg.id)) {
          msg.body = entry.fullMessageBodies.get(msg.id);
          delete msg.body_abridged;
          overlaid = true;
        }
      }
    }
    const previousRefreshError = entry.refreshError;
    const recovering = !!previousRefreshError;
    const same = sameConversation(entry.detail, detail);
    entry.refreshError = null;
    entry.refreshFailures = 0;
    entry.requestsRefreshing = false;
    entry.detail = detail;
    if (recovering && id === state.selected && typeof errorNotice !== "undefined") {
      const errorEl = $("error");
      if (errorEl && !errorEl.hidden && errorEl.querySelector?.("span")?.textContent === previousRefreshError) {
        errorNotice.dismiss();
      }
    }
    const matchingRevalidation = state.openRevalidation?.detail === detail ? state.openRevalidation : state.openRevalidations?.get(id);
    const revalidation = matchingRevalidation?.detail === detail ? matchingRevalidation : null;
    // A 304 skips the cache write only when the cache already holds the validated representation.
    if (!(unmodified && revalidation?.persisted && !overlaid) && typeof persistentConversationCache !== "undefined") persistentConversationCache.saveDetail(id, detail);
    if (revalidation) revalidation.persisted = !overlaid;
    if (!same) entry.nodes = null;
    if (id !== state.selected || state.conversations.get(id) !== entry) return true;
    state.detail = detail;
    state.updateSubmissions?.receive(id, detail.transferSubmissions);
    state.detailRefreshing = changed;
    if (state.dispatchDock?.active === id && (!detail.work_thread.dispatcher || detail.work_thread.attention === "archived")) {
      for (const key of ["sessions", "viewThreads"]) if (state[key]) state[key] = state[key].map(t => t.thread_id === id ? detail.work_thread : t);
      goHome(); return true;
    }
    renderThread();
    if (!same || state.timelineThread !== id || state.timelineRender?.id === id) renderTimeline();
    renderRequests(); renderQueuedMessages(); renderStatus();
    if (recovering && detail.work_thread.browser_session && detail.transferReadSource !== "saved") loadSessionModels();
    // Opening a tab sends its own receipt. Also acknowledge replies rendered
    // while the user stays in the conversation, using only this snapshot's IDs.
    if (markSeen && !detail.deferReadAcknowledgment && !state.paneMode && detail.work_thread.unread_result && !document.hidden && document.hasFocus() &&
        !$("conversation").hidden && (!state.dispatchDock?.active || state.dispatchDock.expanded)) {
      await api(threadPath(id), {seen: true, auto_handle: true, seen_checkpoint_id: detail.work_thread.checkpoint?.id || 0,
        seen_completion_id: detail.work_thread.turn_completion?.id || 0}, {headers: {Prefer: "return=minimal"}});
      await refreshList({background: true, afterMutation: true});
    }
    if (revision !== entry.revision) scheduleDetail();
    return !changed;
  })().finally(() => {
    entry.pending = null;
    entry.streamedItems = null;
    if (id === state.selected && state.conversations.get(id) === entry) renderStatus();
  });
  if (id === state.selected) renderStatus();
  return entry.pending;
}
async function refreshThread({background = false} = {}) {
  // A pane is refreshed by its parent window, rather than its own timer.
  // Reconcile any event snapshot deferred while that pane was inactive.
  if (state.backgroundDetailPending) {
    state.backgroundDetailPending = false;
    return refreshDetail({background});
  }
  if (state.paneMode) state.schedules?.refresh({background: true}).catch(showError);
  const id = state.selected;
  if (!id || !state.detail || isSessionDraft()) return;
  const revision = state.attentionMutations?.get(id)?.revision || 0;
  const thread = await api(threadPath(id), undefined, {priority: background ? "low" : "auto"});
  if (id !== state.selected || !state.detail) return;
  const previous = state.detail.work_thread;
  if (!state.closeWhenDoneSaving?.has(id)) state.detail.close_when_done = thread.close_when_done;
  const forksChanged = JSON.stringify([previous.forked_from, previous.forked_from_turn_id, previous.forked_sessions]) !==
    JSON.stringify([thread.forked_from, thread.forked_from_turn_id, thread.forked_sessions]);
  state.detail.work_thread = reconcileAttentionSnapshot(thread, revision); renderThread(); renderStatus();
  if (forksChanged) { conversationEntry(id).nodes = null; renderTimeline(); }
  if (!thread.browser_session && thread.can_read_history &&
      (previous.updated_at !== thread.updated_at || ["running", "needs input"].includes(thread.status))) scheduleDetail();
}
function renderThread() {
  const detail = state.detail, work = detail.work_thread, checkpoint = work.checkpoint;
  state.threadTabs?.update([work]);
  state.agentTreeController?.update(work);
  $("thread-context").hidden = false;
  renderTitle();
  $("page-location").textContent = state.dispatchDock?.active ? "Dispatcher" : "Thread";
  const inLater = work.attention === "later", archived = work.attention === "archived";
  const parkLabel = inLater ? "Move to Now" : "Move to Later";
  const snoozeMenuLabel = inLater ? "Change return time…" : "Move to Later…";
  $("park").textContent = parkLabel;
  if ($("park").dataset) $("park").dataset.menuLabel = parkLabel;
  if ($("later-split")) $("later-split").hidden = archived;
  $("snooze-thread-button").hidden = archived;
  if ($("snooze-thread-button").classList?.contains("later-caret")) {
    $("snooze-thread-button").textContent = "▾";
    if ($("snooze-thread-button").dataset) $("snooze-thread-button").dataset.menuLabel = snoozeMenuLabel;
    $("snooze-thread-button").setAttribute?.("aria-label", snoozeMenuLabel);
    $("snooze-thread-button").title = snoozeMenuLabel;
  } else $("snooze-thread-button").textContent = snoozeMenuLabel;
  $("park").hidden = archived || Boolean(work.snoozed);
  $("resume-snooze").hidden = !(work.snoozed || work.snooze_due);
  $("resume-snooze").textContent = work.snooze_due ? "Dismiss reminder" : "Move to Now";
  $("snooze-status").textContent = snoozeLabel(work);
  const headerWork = headerThread();
  for (const id of ["snooze-thread-button", "resume-snooze"]) $(id).disabled = !headerWork || state.updatingThreads.has(work.thread_id);
  $("handle-response").hidden = !work.can_handle_response;
  $("handle-response").disabled = !headerWork || state.updatingThreads.has(work.thread_id);
  $("organize-thread").textContent = work.project_id ? "Change group" : "Add to group";
  $("quiet-thread").textContent = work.quiet ? "Turn off quiet" : "Make quiet";
  $("collapse-background").textContent = work.collapse_background_activity ? "Show background activity" : "Collapse background activity";
  const signature = JSON.stringify(work);
  if ($("checkpoint").dataset.signature === signature) return;
  const sameThread = $("checkpoint").dataset.thread === work.thread_id;
  const restore = sameThread ? captureContextFocus() : null;
  const expandedCheckpoint = sameThread && $("checkpoint-extras")
    .querySelector('.current-checkpoint[aria-expanded="true"]')?.dataset.checkpointId;
  const opened = new Set([...$("context-info").querySelectorAll("details[open]")].map(el => el.dataset.section));
  $("checkpoint").dataset.signature = signature; $("checkpoint").dataset.thread = work.thread_id;
  const phase = checkpoint?.phase;
  const contextHeading = node("div", null, "context-heading");
  contextHeading.append(node("h3", "Context"));
  if (phase) contextHeading.append(node("span", phase[0].toUpperCase() + phase.slice(1), "context-phase"));
  $("checkpoint").replaceChildren(contextHeading);
  if (work.checkpoint_stale) $("checkpoint").append(node("p", "This checkpoint predates the latest turn. Review the conversation for newer work.", "stale-checkpoint"));
  if (checkpoint?.summary) $("checkpoint").append(node("p", checkpoint.summary, "checkpoint-summary"));
  if (checkpoint?.next_action) {
    const next = node("p", null, "checkpoint-next");
    const owner = {__proto__: null, user: "You", agent: "Agent", external: "External"}[checkpoint.next_actor];
    // The shared panel moves into the mobile sheet without a new render.
    if (work.checkpoint_stale) {
      const label = owner ? "Previous instruction (" + owner + ") " : "Previous instruction ";
      next.append(node("span", label, "previous-instruction"));
    }
    next.append(node("strong", owner ? owner + " next: " : "Next: "), node("span", checkpoint.next_action));
    $("checkpoint").append(next);
  }
  const original = node("details", null, "original-request-section");
  original.dataset.section = "original";
  original.open = sameThread && opened.has("original");
  original.append(node("summary", "Original request"), node("p", work.original_request || "No original request saved.", "original-request"));
  $("checkpoint").append(original);
  $("context-reuse").replaceChildren();
  if (checkpoint?.context_lifecycle) globalThis.agentCoordContextLifecycle?.render($("context-reuse"), work);
  $("checkpoint-extras").replaceChildren();
  const links = node("div", null, "thread-links");
  for (const link of work.links) {
    const row = node("div", null, "thread-link");
    row.dataset.reference = JSON.stringify([link.id, link.target]);
    let label = node("span", link.label);
    try { const url = new URL(link.target); if (["http:", "https:"].includes(url.protocol)) { label = node("a", link.label + " ↗"); label.href = url.href; label.target = "_blank"; label.rel = "noopener noreferrer"; } } catch (_) { /* Local references are displayed as text. */ }
    label.title = link.target;
    row.append(node("small", link.kind.replaceAll("_", " "), "muted"), label);
    // Prefer directory boundaries, then filename and query separators. A wbr
    // adds a wrapping opportunity without inserting a character into the path.
    const target = node("code");
    const directories = link.target.split(/(?<=[/\\])(?![/\\])/);
    const tail = directories.pop().split(/(?<=[_?&#])(?![_?&#])/);
    for (const part of directories.concat(tail)) {
      if (target.childNodes.length) target.append(node("wbr"));
      target.append(part);
    }
    row.append(target);
    const remove = node("button", "×", "quiet"); remove.setAttribute("aria-label", "Remove " + link.label);
    remove.onclick = () => action(async () => { await api(threadPath(work.thread_id) + "/links", {remove: link.id}); await refreshThread(); await refreshList(); }, remove);
    row.append(remove); links.append(row);
  }
  $("checkpoint-extras").append(links);
  if (work.forked_from || work.forked_sessions?.length) $("checkpoint-extras").append(forkLinks(work));
  if (work.children?.length) {
    const children = node("details"); children.dataset.section = "children"; children.open = sameThread && opened.has("children"); children.append(node("summary", "Delegated sessions · " + work.children.length));
    for (const child of work.children) {
      const button = node("button", child.title + " · " + (child.checkpoint?.phase || "No checkpoint yet"), "quiet");
      button.dataset.child = child.thread_id;
      button.onclick = () => action(() => select(child.thread_id));
      children.append(button);
    }
    $("checkpoint-extras").append(children);
  }
  // A recent open carries the latest checkpoint and the count; the complete
  // history transfers the first time its disclosure opens and is kept until
  // the count or the latest checkpoint changes.
  const checkpointCount = work.checkpoints_deferred ? work.checkpoint_count : work.checkpoints?.length;
  if (checkpointCount > 1) {
    const history = node("details"); history.dataset.section = "history"; history.open = sameThread && opened.has("history"); history.append(node("summary", "Checkpoint history · " + checkpointCount));
    if (work.checkpoints_deferred) {
      const fill = () => { if (history.open && !history.dataset.filled) { history.dataset.filled = "1"; fillCheckpointHistory(history, work, checkpointCount, expandedCheckpoint); } };
      history.addEventListener("toggle", fill);
      fill();
    } else appendCheckpointEntries(history, work.checkpoints, work, expandedCheckpoint);
    $("checkpoint-extras").append(history);
  }
  if (checkpoint) {
    const savedAt = new Date(checkpoint.refreshed_at * 1000);
    const author = checkpoint.author === "user" ? "Edited by you" : "Saved by agent";
    const valid = Number.isFinite(savedAt.getTime());
    const label = valid ? savedAt.toLocaleString([], {month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
      ...(savedAt.getFullYear() !== new Date().getFullYear() ? {year: "numeric"} : {})}) : "Time unavailable";
    const provenance = node("small", null, "muted checkpoint-saved");
    const stamp = node("span", author + " · ");
    stamp.append(node("span", label, "checkpoint-time"));
    provenance.append(stamp);
    if (valid) {
      provenance.title = savedAt.toLocaleString();
      stamp.dataset.precise = provenance.title;
      provenance.tabIndex = 0;
    }
    $("checkpoint-extras").append(provenance);
  }
  $("resume-browser").hidden = !work.can_resume || work.attention === "archived";
  restore?.();
}

function contextActionKey(element) {
  if (element.id) return element.id;
  const row = element.closest(".thread-link");
  if (row) return element.tagName + row.dataset.reference;
  if (element.matches("summary")) return element.parentElement.dataset.section;
  if (element.dataset.checkpointId) return "checkpoint:" + element.dataset.checkpointId;
  if (element.matches(".checkpoint-saved")) return "provenance";
  return element.dataset.child ? "child:" + element.dataset.child : element.getAttribute("href");
}

// Preserve the reader's scroll unless a fully visible focus would leave the viewport.
function captureContextFocus() {
  const info = $("context-info");
  const active = globalThis.document?.activeElement;
  if (!active || !info.contains(active) || !info.closest(".conversation")) return;
  const panel = getComputedStyle(info).overflowY === "auto" ? info : $("context-panel");
  const scroll = panel.scrollTop;
  const bounds = panel.getBoundingClientRect();
  const before = active.getBoundingClientRect();
  // Scroll alignment can round to a whole pixel while layout stays fractional.
  // Allow only that rounding error, so a one-pixel scroll-away still wins.
  const fits = (box, viewport) => box.top >= viewport.top - 0.5 && box.bottom <= viewport.bottom + 0.5;
  const visible = before.height && fits(before, bounds);
  const key = contextActionKey(active);
  return () => {
    let target = active;
    if (!info.contains(active) || active.hidden) {
      target = key && [...info.querySelectorAll("summary, a, button, .checkpoint-saved")]
        .find(control => contextActionKey(control) === key && control.getClientRects().length);
      // Never transfer focus to the next remove button or a different destination.
      (target || $("thread-context")).focus({preventScroll: true});
    }
    panel.scrollTop = scroll;
    if (!visible || !target) return;
    const after = target.getBoundingClientRect();
    const viewport = panel.getBoundingClientRect();
    if (!fits(after, viewport)) {
      const desired = Math.max(viewport.top, Math.min(before.top, viewport.bottom - after.height));
      panel.scrollTop += after.top - desired;
    }
  };
}

function guardContextPress(info) {
  let press;
  info.addEventListener("pointerdown", event => {
    const control = event.target.closest("button, a, summary");
    press = control && {control, bounds: control.getBoundingClientRect(), signature: $("checkpoint").dataset.signature};
  }, true);
  info.addEventListener("pointercancel", () => { press = null; }, true);
  const verify = event => {
    const start = press;
    press = null;
    if (!start || !event.detail || !info.closest(".conversation")) return;
    const current = start.control.getBoundingClientRect();
    if (!start.control.contains(event.target) || start.signature !== $("checkpoint").dataset.signature ||
        ["top", "left", "width", "height"].some(side => current[side] !== start.bounds[side])) {
      event.preventDefault();
      event.stopImmediatePropagation();
    }
  };
  info.addEventListener("click", verify, true);
  info.addEventListener("auxclick", verify, true);
}

function matchesCurrentCheckpoint(entry, work) {
  const current = work.checkpoint;
  return !work.checkpoint_stale && Number.isSafeInteger(current?.id) && current.id > 0 &&
    entry.id === current.id && entry.phase === current.phase && Boolean(current.summary) &&
    entry.summary === current.summary && entry.next_actor === current.next_actor &&
    entry.next_action === current.next_action && Number.isFinite(entry.created_at) &&
    entry.created_at === current.created_at;
}

function appendCheckpointEntries(history, entries, work, expandedCheckpoint) {
  for (const [index, entry] of entries.entries()) {
    const item = node("article", null, "checkpoint-entry");
    if (index === 0 && matchesCurrentCheckpoint(entry, work)) {
      const toggle = node("button", "Current checkpoint", "quiet current-checkpoint");
      toggle.type = "button";
      toggle.dataset.checkpointId = String(entry.id);
      toggle.setAttribute("aria-expanded", String(expandedCheckpoint === toggle.dataset.checkpointId));
      toggle.onclick = () => toggle.setAttribute("aria-expanded", String(toggle.getAttribute("aria-expanded") !== "true"));
      item.append(toggle);
    }
    item.append(node("small", entry.phase + " · " + new Date(entry.created_at * 1000).toLocaleString(), "muted"),
      node("p", entry.summary));
    if (entry.next_action) item.append(node("p", "Next (" + entry.next_actor + "): " + entry.next_action));
    history.append(item);
  }
}
const CHECKPOINT_HISTORY_CACHE_LIMIT = 16;
async function fillCheckpointHistory(history, work, count, expandedCheckpoint) {
  const histories = state.checkpointHistories ||= new Map();
  const key = work.thread_id + ":" + count + ":" + (work.checkpoint?.id ?? 0);
  let entries = histories.get(key);
  history.querySelector(".checkpoint-history-loading")?.remove();
  let placeholder;
  if (!entries) {
    placeholder = node("p", "Loading checkpoint history…", "muted checkpoint-history-loading");
    history.append(placeholder);
    // A same-thread refresh may replace the disclosure during the transfer.
    const pending = state.pendingCheckpointHistories ||= new Map();
    try {
      if (!pending.has(key)) {
        pending.set(key, api("conversations/" + encodeURIComponent(work.thread_id) + "/checkpoints"));
      }
      const response = await pending.get(key);
      entries = Array.isArray(response?.data) ? response.data : [];
    } catch (error) {
      placeholder.textContent = "Checkpoint history is unavailable. " + (error?.message || "");
      delete history.dataset.filled;
      return;
    } finally {
      pending.delete(key);
    }
    histories.delete(key); histories.set(key, entries);
    while (histories.size > CHECKPOINT_HISTORY_CACHE_LIMIT) histories.delete(histories.keys().next().value);
  }
  const restore = history.isConnected ? captureContextFocus() : null;
  placeholder?.remove?.();
  appendCheckpointEntries(history, entries, work, expandedCheckpoint);
  restore?.();
}
function renderTitle() {
  const editing = !!state.titleEdit && state.titleEdit.id === state.selected;
  const saving = editing && state.titleEdit.saving;
  $("title-heading").hidden = editing;
  $("rename-form").hidden = !editing;
  $("session-name").textContent = state.detail?.work_thread.title || "Opening thread…";
  $("session-name").disabled = !state.detail;
  $("session-name").setAttribute?.("aria-label", "Rename thread · " + $("session-name").textContent);
  // One origin line: the conversation a fork came from, or the one a provider's own
  // subagent reports to. Only that conversation can message the subagent.
  const parent = subagentParent(state.detail?.work_thread);
  const source = parent || state.detail?.work_thread.forked_from;
  $("thread-origin").hidden = !source;
  $("thread-origin").replaceChildren();
  if (source) {
    const link = node("a", source.title);
    link.href = "#" + encodeURIComponent(source.thread_id);
    link.onclick = event => { event.preventDefault(); action(() => select(source.thread_id)); };
    $("thread-origin").append(parent ? "Subagent of " : "Forked from ", link);
    if (parent) $("thread-origin").append(" · Read only");
  }
  $("rename-name").disabled = !!saving;
  $("rename-hint").textContent = saving ? "Saving…" : state.titleEdit?.error || "Enter or click away to save · Esc to cancel";
  $("rename-hint").setAttribute?.("role", state.titleEdit?.error ? "alert" : "status");
}
// The conversation that started a provider's own subagent.
function subagentParent(work) {
  const id = work?.native_subagent?.parent_thread_id;
  if (!id) return null;
  const parent = state.sessions.find(thread => thread.thread_id === id) || state.agentTreeController?.tree?.nodes.get(id);
  return {thread_id: id, title: parent?.title || "its parent conversation"};
}
function conversationTitleControl() {
  const title = $("session-name");
  if (title.getClientRects?.().length === 0)
    return $("conversation-tabs").querySelector('[aria-selected="true"][aria-controls="conversation"]') || title;
  return title;
}
function startTitleEdit() {
  if (!state.detail || state.titleEdit?.saving) return;
  const saved = state.titleDrafts?.get(state.selected);
  state.titleEdit = {id: state.selected, saving: false, error: saved?.error || ""};
  $("rename-name").value = saved?.value ?? state.detail.work_thread.title;
  $("rename-name").setCustomValidity("");
  renderTitle();
  $("rename-name").focus(); $("rename-name").select();
}
function cancelTitleEdit({focus = true} = {}) {
  if (state.titleEdit?.saving) return;
  state.titleDrafts?.delete(state.titleEdit?.id);
  state.titleEdit = null;
  renderTitle();
  if (focus) conversationTitleControl().focus();
}
async function persistThreadTitle(id, title) {
  await api(threadPath(id), {title});
  for (const list of [state.sessions, state.viewThreads]) for (const thread of list || [])
    if (thread.thread_id === id) thread.title = title;
  const cached = state.conversations?.get(id)?.detail;
  if (cached?.work_thread) cached.work_thread.title = title;
  if (state.detail?.work_thread?.thread_id === id) {
    state.detail.work_thread.title = title;
    renderTitle();
  }
  refreshList().catch(error => showError(error));
}
async function saveTitleEdit({focus = true} = {}) {
  const edit = state.titleEdit;
  if (!edit || edit.saving || edit.id !== state.selected) return;
  const value = $("rename-name").value, title = value.trim();
  const draft = {value};
  (state.titleDrafts ||= new Map()).set(edit.id, draft);
  if (!title || title.length > 160) {
    edit.error = "Enter a thread title between 1 and 160 characters.";
    state.titleDrafts.set(edit.id, {value, error: edit.error});
    $("rename-name").setCustomValidity(edit.error);
    if (focus) $("rename-name").reportValidity();
    renderTitle(); return;
  }
  if (title === state.detail?.work_thread.title) { cancelTitleEdit({focus}); return; }
  edit.saving = true; edit.error = ""; renderTitle();
  try {
    await persistThreadTitle(edit.id, title);
    if (state.titleDrafts.get(edit.id) === draft) state.titleDrafts.delete(edit.id);
    edit.saving = false;
    if (state.titleEdit === edit && state.selected === edit.id) cancelTitleEdit({focus});
  } catch (error) {
    edit.error = "Couldn’t save the title. " + error.message;
    if (state.titleDrafts.get(edit.id) === draft) state.titleDrafts.set(edit.id, {value, error: edit.error});
    throw error;
  } finally {
    edit.saving = false;
    if (state.titleEdit === edit) renderTitle();
  }
}
function sessionPermissionsUnavailable() {
  const detail = state.detail, work = detail?.work_thread;
  return !work?.browser_session || state.detailRefreshing || !!detail.running || work.attention === "archived" || sessionBusy() || state.closing.has(state.selected);
}
function sessionPermissionLabel(session) {
  const remembered = state.selected === "new-session" ? state.newSessionDraft?.permissionChoices?.[session?.client] : null;
  const mode = session?.permission_modes?.find(mode => mode.id === session.permission_mode) || (remembered?.id === session?.permission_mode ? remembered : null);
  return mode?.label || session?.permission_mode || "";
}
function renderSessionSettings() {
  const session = state.detail?.session, work = state.detail?.work_thread, browserSession = !!work?.browser_session;
  $("workspace").textContent = session?.cwd || work?.cwd || "";
  $("workspace").title = $("workspace").textContent;
  const directoryChoice = $("draft-working-directory");
  if (directoryChoice) {
    directoryChoice.hidden = !isSessionDraft() || !!state.newSessionDraft?.createdId;
    if (!directoryChoice.hidden) {
      const path = $("draft-path"), destination = session?.cwd || "Folder…";
      if (path.textContent !== destination) {
        // Prefer a break at a directory boundary without altering the copied path.
        const parts = destination.split("/");
        if (parts.length === 1) path.textContent = destination;
        else path.replaceChildren(parts[0], ...parts.slice(1).flatMap(part => ["/", node("wbr"), part]));
      }
      directoryChoice.title = "Working directory: " + destination;
      directoryChoice.setAttribute?.("aria-label", "Choose working directory: " + destination);
    }
  }
  renderThreadInstructions(session);
  const group = state.organization?.projects?.find(group => group.id === work?.project_id);
  $("status-group").hidden = !work?.project_id;
  const groupLabel = group?.name || work?.project_name || "Group";
  if ($("status-group").textContent !== groupLabel) $("status-group").textContent = groupLabel;
  $("status-group").title = "Change group · " + $("status-group").textContent;
  $("status-group").setAttribute?.("aria-label", $("status-group").title);
  $("session-settings").hidden = !browserSession;
  const label = sessionPermissionLabel(session);
  const permissionLabel = label ? "Permissions · " + label : "Permissions";
  // WebKit can drop a click if its text node is replaced between pointerdown/up.
  if ($("edit-permissions").textContent !== permissionLabel) $("edit-permissions").textContent = permissionLabel;
  $("edit-permissions").disabled = sessionPermissionsUnavailable();
  state.permissionMenu?.sync(composerDraftId(), $("edit-permissions").disabled);
  const draft = state.selected === "new-session" ? state.newSessionDraft : null;
  const feedback = draft ? draft.commandFeedback : state.commandFeedback.get(state.selected);
  const message = $("command-feedback");
  const access = draft && $("draft-access");
  const localPermission = draft && !draft.createdId && /^Permissions: /.test(feedback);
  // Keep one live region. Only move it when entering or leaving local permission feedback.
  if (localPermission) {
    if (message.parentElement !== access.parentElement) access.after(message);
  } else if (message.previousElementSibling?.id === "draft-access") {
    $("queued-messages").after(message);
  }
  if (draft) {
    access.hidden = !!draft.createdId || localPermission;
    const value = label || (session.yolo ? "Full access, no approvals" : "Approval prompts enabled");
    if (access.textContent !== value) access.textContent = value;
  }
  const permissions = draft && session?.permission_mode ? null : /^Permissions: (yolo|default)\b/.exec(feedback || "")?.[1];
  const summary = permissions === "yolo" ? "YOLO · Full access, no approvals"
    : permissions === "default" ? "Permissions · Approval prompts enabled" : feedback || "";
  message.title = permissions ? feedback : "";
  message.hidden = !browserSession || !feedback;
  if (message.textContent !== summary) message.textContent = summary;
  renderModelPicker();
}
// New Session's Instructions control and a bound thread's read-only indicator.
function renderThreadInstructions(session) {
  const trigger = $("draft-instructions"), pinned = $("status-instructions");
  const supported = !!state.config?.threadInstructions && globalThis.ThreadInstructions;
  const draft = isSessionDraft() && !state.newSessionDraft?.createdId ? state.newSessionDraft : null;
  if (trigger) {
    trigger.hidden = !supported || !draft;
    if (supported && draft) {
      const binding = ThreadInstructions.normalized(draft.binding);
      const key = (draft.session.client || "codex") + "\n" + (draft.session.cwd || "");
      if ((binding.system_instructions || binding.primary_agent) && draft.bindingCheck?.key !== key) {
        // Provider or folder changed: recheck support before anything is sent.
        const check = draft.bindingCheck = {key, problem: null};
        state.threadInstructions.check(draft).then(problem => { check.problem = problem; },
          error => { check.problem = error.message; }).finally(() => { if (state.newSessionDraft === draft) renderStatus(); });
      }
      const problem = binding.system_instructions || binding.primary_agent ? draft.bindingCheck?.problem : null;
      const label = ThreadInstructions.label(binding, problem);
      if (trigger.textContent !== label) trigger.textContent = label;
      trigger.classList.toggle("is-set", !!(binding.system_instructions || binding.primary_agent) && !problem);
      trigger.classList.toggle("has-problem", !!problem);
      trigger.title = problem || (label === "Instructions…" ? "Add system instructions or choose an agent for this thread" : "Thread instructions: " + label);
      trigger.setAttribute("aria-label", trigger.title);
    }
  }
  if (pinned) {
    const summary = !draft && session?.instruction_binding;
    pinned.hidden = !supported || !summary;
    const label = summary ? ThreadInstructions.pinnedLabel(summary) : "";
    if (pinned.textContent !== label) pinned.textContent = label;
    pinned.title = summary ? "Fixed thread instructions · " + label : "";
    pinned.setAttribute("aria-label", pinned.title);
  }
}
async function editDraftInstructions() {
  const draft = isSessionDraft() && !state.newSessionDraft.createdId ? state.newSessionDraft : null;
  if (!draft) return;
  await state.threadInstructions.edit(draft, {
    isCurrent: () => isSessionDraft() && state.newSessionDraft === draft,
    trigger: $("draft-instructions"),
    onSave: binding => {
      draft.binding = binding;
      draft.bindingCheck = {key: (draft.session.client || "codex") + "\n" + (draft.session.cwd || ""), problem: null};
      renderStatus();
      navigation?.remember?.();
    },
  });
}
async function newSessionWithInstructions({client, binding}) {
  // Start or reuse a fresh draft; the selection is copied, never linked.
  if (state.newSessionDraft?.createdId) state.newSessionDraft = null;
  await newSession();
  const draft = state.newSessionDraft;
  if (!draft || draft.createdId) return;
  if (client && draft.session.client !== client) selectDraftModel({client, model: null});
  draft.binding = {...binding};
  draft.bindingCheck = null;
  renderStatus();
}
async function sessionPermissionCatalog(session) {
  const client = session.client || state.detail?.work_thread?.client || "codex";
  let catalog = session.permission_modes ? session : state.config?.permission_modes?.[client];
  if (!catalog?.permission_modes?.length) catalog = await api("permission-modes?client=" + encodeURIComponent(client) + "&yolo=" + Boolean(session.yolo) + (session.cwd ? "&cwd=" + encodeURIComponent(session.cwd) : ""));
  const current = session.permission_mode || catalog.permission_mode;
  const modes = [...(catalog.permission_modes || [])];
  if (current && !modes.some(mode => mode.id === current)) modes.push({id: current, label: current + " (current)",
    available: false, reason: "This session's current mode is not available for a new selection."});
  return {permission_mode: current, permission_modes: modes, permission_mode_effective: session.permission_mode_effective ?? catalog.permission_mode_effective ?? null};
}
function openSessionPermissions(event) {
  if (sessionPermissionsUnavailable()) return;
  const id = state.selected, session = state.detail.session, draft = state.newSessionDraft;
  const source = event?.currentTarget || $("edit-permissions");
  // The actions sheet closes before the permission handler runs. In a compact
  // draft only More remains visible. Resolve again on layout changes.
  const anchor = () => [source, $("edit-permissions"), $("mobile-chat-actions"), $("composer-more")]
    .find(button => button?.getBoundingClientRect().width);
  const trigger = anchor();
  if (!trigger) return;
  return state.permissionMenu.open(trigger, {id: composerDraftId(id), anchor,
    load: () => sessionPermissionCatalog(session),
    select: mode => saveSessionPermissions(mode, {id, client: session.client, draft}),
  });
}
async function saveSessionPermissions(mode, {id = state.selected, client = state.detail?.session?.client, draft = state.newSessionDraft} = {}) {
  if (state.selected !== id || state.detail?.session?.client !== client || id === "new-session" && draft !== state.newSessionDraft || sessionPermissionsUnavailable())
    throw new Error("This conversation changed. Open Permissions again to choose a mode.");
  if (!mode?.id || mode.available === false) throw new Error("This permission mode is unavailable.");
  const localDraft = id === "new-session" && draft && draft === state.newSessionDraft && !draft.createdId;
  const body = {permission_mode: mode.id};
  if (localDraft) {
    Object.assign(draft.session, body);
    (draft.permissionChoices ||= {})[client] = mode;
    if (/^Permissions: /.test(draft.commandFeedback)) draft.commandFeedback = null;
  } else {
    const session = await api(sessionPath(draft?.createdId && id === "new-session" ? draft.createdId : id), body);
    if (id === state.selected && state.detail) {
      state.detail.session = session;
      if (id === "new-session" && draft === state.newSessionDraft && /^Permissions: /.test(draft?.commandFeedback))
        draft.commandFeedback = null;
    }
  }
  if (id === state.selected) renderStatus();
  if (!localDraft) await refreshList();
}
function renderStatus() {
  globalThis.OpenUIThread?.availability(state.selected, !state.detail?.work_thread?.browser_session ||
    state.detail.work_thread.attention === "archived" || state.closing?.has(state.selected));
  const preloadedSidecars = state.conversations?.get(state.selected)?.sidecars;
  state.sidecars?.showThread(state.detail?.work_thread, $("thread-sidecars-toggle"), preloadedSidecars);
  const sidecarButton = $("attach-sidecar");
  if (sidecarButton) sidecarButton.hidden = isSessionDraft() || !state.detail?.work_thread?.browser_session || state.detail?.work_thread?.attention === "archived";
  state.schedules?.renderThread($("thread-schedules"), state.selected);
  state.asks?.showThread(isSessionDraft() ? null : state.selected)?.catch(showError);
  globalThis.agentCoordSpeech?.update(state.selected, state.detail, state.config);
  state.rollUp?.changed();
  renderSessionSettings();
  renderTurnElapsed();
  globalThis.agentCoordThreadUsage?.render($("thread-usage"), state.detail?.work_thread?.usage,
    state.detail?.work_thread?.thread_id === state.selected ? state.selected : null);
  const running = !!state.detail?.running;
  const session = state.sessions.find(s => s.thread_id === state.selected);
  const work = state.detail?.work_thread;
  const thread = session || work;
  const browserSession = Boolean(work ? work.browser_session : thread?.browser_session);
  const dispatcher = Boolean(work ? work.dispatcher : thread?.dispatcher);
  const docked = !!state.dispatchDock?.active;
  state.mobileChat?.layoutComposer(docked);
  $("dispatcher-permissions").hidden = !docked;
  $("dispatcher-permissions").disabled = $("edit-permissions").disabled;
  if ($("dispatcher-permissions").textContent !== $("edit-permissions").textContent)
    $("dispatcher-permissions").textContent = $("edit-permissions").textContent;
  if (docked && state.detail && !state.detailRefreshing) {
    state.dispatchDock.update(state.detail);
    state.dispatchWorkspace?.update(state.viewThreads, state.detail);
  }
  if ($("dispatch-direct-label")) $("dispatch-direct-label").hidden = !dispatcher;
  const recipient = state.agentTreeController?.recipient();
  const activeClient = work?.client || thread?.client;
  // ACP channels advertise conditional steering independently for each thread.
  const steerable = ["codex", "claude", "muse"].includes(activeClient) || Boolean((work || thread)?.can_steer);
  const composerLabel = recipient ? "Message " + recipient : dispatcher ? "Send a request" : activeClient === "muse" ? "Message Muse" : activeClient === "kimi" ? "Message Kimi" : activeClient === "antigravity" ? "Message Antigravity" : activeClient === "claude" ? "Message Claude" : "Message Codex";
  if ($("agent-recipient")) {
    $("agent-recipient").hidden = !recipient;
    $("agent-recipient").textContent = recipient ? "Messaging " + recipient : "";
  }
  $("message-label").textContent = composerLabel;
  const archived = (work?.attention || thread?.attention) === "archived";
  const status = thread ? threadGrouping.status(thread) : null;
  const active = running || status?.key === "running";
  const phase = thread ? threadGrouping.phaseLabel?.(thread) : "";
  $("status").textContent = state.detail?.requests?.length ? "Needs input" : active || status?.key === "completed" || phase && status?.label === phase ? "" :
    thread && thread.response_state !== "reply" ? status.label : "";
  $("status").hidden = !$("status").textContent;
  const reconnecting = running && state.detail?.thread?.turns?.some(turn => turn.id === state.detail.activeTurn
    && turn.status === "inProgress" && turn.retryDiagnostic?.willRetry === true);
  state.mobileChat?.status(state.detail?.requests?.length ? "Needs input" : reconnecting ? "Provider reconnecting" : active ? "Working" : status?.label || "Ready",
    state.detail?.requests?.length ? "input" : active ? "running" : status?.key || "idle");
  $("composer").hidden = !browserSession && !(!state.detail && state.detailRefreshing);
  renderDetailRefresh();
  const starting = !dispatcher && running && !state.detail?.activeTurn;
  const fallbackSession = state.sessions?.find(s => s.thread_id === state.selected);
  const activeClientForSend = work?.client || fallbackSession?.client;
  const knownBrowserSession = Boolean(work ? work.browser_session : fallbackSession?.browser_session);
  const orderedInput = !dispatcher && state.outgoing?.pendingTransferCounts?.has(state.selected) &&
    ["codex", "claude"].includes(activeClientForSend);
  const ordinaryStartingInput = starting && (orderedInput || state.detail?.acceptsUntargetedInput) && ["codex", "claude"].includes(activeClientForSend);
  const invalidatedColdRead = Boolean(state.detailRefreshing && state.detail && !fallbackSession);
  const optimisticAllowed = knownBrowserSession && Boolean(state.detail || fallbackSession) && !invalidatedColdRead;
  $("send").disabled = !optimisticAllowed || (starting && !ordinaryStartingInput) || archived || sessionBusy() || !!state.attachments?.pending() || state.closing.has(state.selected);
  if ($("composer-quiet")) {
    $("composer-quiet").setAttribute?.("aria-pressed", String(Boolean(state.quietNext)));
    $("composer-quiet").disabled = archived || !optimisticAllowed;
  }
  const sendAction = dispatcher ? "Send request" : orderedInput ? "Send after pending messages" : running && !ordinaryStartingInput ? (!steerable ? "Queue message" : "Steer current turn") : "Send message";
  $("send").setAttribute?.("aria-label", sendAction);
  $("send").title = sendAction + " (Enter)";
  $("queue").hidden = dispatcher || !running || !steerable;
  $("queue").disabled = $("send").disabled || starting || !!orderedInput;
  $("message").disabled = archived || !!state.transferLocks?.has(state.selected);
  $("stop").hidden = !running;
  $("close-thread").textContent = archived ? "Reopen" : running || ["running", "needs input"].includes(work?.status) && !work.native_subagent ? "Stop and close" : "Close thread";
  const headerWork = headerThread(), headerDraftWork = headerThread({draft: true});
  state.headerTarget = headerDraftWork ? {thread: {...headerDraftWork}, revision: state.navigationRevision} : null;
  $("close-thread").disabled = !headerWork || state.closing.has(state.selected);
  renderCloseWhenDone();
  $("fork-thread").hidden = !["codex", "claude"].includes(activeClient);
  $("fork-thread").disabled = !headerWork || state.detailRefreshing || !work?.can_fork || active || !!state.detail?.requests?.length || state.forking || state.closing.has(state.selected);
  $("park").disabled = !headerWork || archived || state.closing.has(state.selected);
  for (const id of ["snooze-thread-button", "resume-snooze", "handle-response"])
    $(id).disabled = !headerWork || !!state.updatingThreads?.has(headerWork.thread_id);
  $("assign-workspace-project").disabled = !headerWork;
  $("edit-checkpoint").disabled = !state.detail;
  $("add-link").disabled = !state.detail;
  $("session-name").disabled = $("rename-thread").disabled = !state.detail || isSessionDraft();
  $("organize-thread").disabled = !headerDraftWork;
  $("quiet-thread").disabled = !headerWork;
  $("collapse-background").disabled = !headerWork;
  $("move-thread").textContent = isSessionDraft() ? "Choose working directory…" : "Move working directory…";
  $("move-thread").disabled = !headerDraftWork || !!threadMoveUnavailable(work) || state.detailRefreshing;
  $("move-thread").title = threadMoveUnavailable(work);
  $("composer-hint").textContent = archived ? "Reopen this thread to continue." : running ? (!steerable ? "Enter to queue after this turn · Shift + Enter for a new line" : "Enter to steer · Tab to queue after this turn · Shift + Enter for a new line") : "Enter to send · Shift + Enter for a new line · /cd · /model · /help";
  if (!archived && !running && activeClient === "codex") $("composer-hint").textContent += " · $ skills";
  if (dispatcher && !archived) $("composer-hint").textContent = "Requests route to conversations that answer you directly.";
  if (state.detailRefreshing && !state.detail && !thread) $("composer-hint").textContent = "Opening conversation…";
  const openingCold = state.detailRefreshing && !state.detail && !thread;
  let prompt = archived || openingCold ? $("composer-hint").textContent :
    dispatcher ? "Send a request…" : running ? "Add a follow-up…" : "Message…";
  const mobilePrompt = prompt;
  if (state.selected !== "new-session" && !archived && !openingCold && !dispatcher && !running &&
      typeof document !== "undefined" && document.activeElement === $("message") &&
      !document.body.classList.contains("mobile-chat")) prompt = "Shift+Enter for a new line · / for commands";
  $("message").placeholder = prompt;
  $("composer-tooltip").textContent = $("composer-hint").textContent;
  state.mobileChat?.placeholder(prompt, mobilePrompt);
  state.attachments?.render();
  state.slashCommands?.render();
  state.mentions?.render();
  state.resizeComposer?.();
  if (state.paneMode) globalThis.agentCoordPane?.updateStatus();
  state.reviewUI?.render(state.detail, isSessionDraft() ? state.newSessionDraft?.draftId || state.selected : state.selected);
  if (state.mobileChat?.dialog?.open) state.mobileChat.refreshSheet();
}
function renderDetailRefresh() {
  const work = state.detail?.work_thread || state.sessions.find(row => row.thread_id === state.selected);
  const messageId = work?.wake_message_id;
  const paused = !!messageId && work.thread_id === state.selected && work.attention !== "archived";
  $("inbox-pause").hidden = !paused;
  if (paused) {
    const threadId = work.thread_id;
    const resume = $("resume-inbox");
    $("inbox-pause-reason").textContent = "Inbox paused at message #" + messageId + ". " + (work.wake_pause_reason || "");
    resume.disabled = !!state.detailRefreshing || !!state.detail?.running || !!state.resumingInboxes?.has(threadId);
    resume.onclick = () => action(async () => {
      state.resumingInboxes ??= new Set();
      if (state.resumingInboxes.has(threadId)) return;
      state.resumingInboxes.add(threadId);
      resume.disabled = true;
      try {
        await api(threadPath(threadId) + "/resume-inbox", {expected_message_id: messageId});
      } finally {
        state.resumingInboxes.delete(threadId);
        if (state.selected === threadId) await refreshDetail();
        await refreshList();
      }
    });
  }
  const entry = state.conversations?.get(state.selected);
  const visible = !!state.selected && !isSessionDraft() && !!(state.detailRefreshing || entry?.refreshError);
  $("conversation-refresh").hidden = !visible;
  if (!visible) return;
  const failed = !!entry?.refreshError;
  $("conversation-refresh-message").textContent = failed
    ? "Couldn’t refresh this conversation." + (entry.retryTimer || entry.pending ? " Retrying…" : "")
    : "Refreshing conversation…";
  const retry = $("retry-conversation");
  retry.hidden = !failed;
  retry.disabled = !!entry?.pending;
  retry.onclick = () => {
    entry.refreshFailures = 0;
    return action(() => refreshDetail());
  };
}
function renderCloseWhenDone() {
  const button = $("close-when-done"), detail = state.detail, work = detail?.work_thread;
  const request = detail?.close_when_done;
  const pending = ["queued", "closing"].includes(request?.status);
  const armed = !!request?.success_only && pending;
  const kept = request?.success_only && ["cancelled", "failed"].includes(request.status) && !detail?.running;
  button.hidden = !work?.browser_session || work.attention === "archived";
  button.textContent = request?.status === "closing" && armed ? "Closing…" : armed ? "Close when done ✓" : kept ? "Kept open" : "Close when done";
  button.setAttribute?.("aria-pressed", String(armed));
  button.disabled = !detail || state.detailRefreshing || state.closing.has(state.selected) ||
    state.closeWhenDoneSaving?.has(state.selected) || request?.status === "closing" || pending && !armed || !armed && !detail.running;
  button.title = kept ? "Thread kept open: " + (request.error || "Automatic closure was cancelled.") : armed
    ? "Close after successful completion. Click to cancel. New input cancels automatic closure."
    : detail?.running ? "Close after successful completion; keep open for blockers, approvals, or required review."
    : "Start a task, then enable automatic closure after successful completion.";
}
function timestampSeconds(value) {
  return typeof value === "number" ? (value > 1e12 ? value / 1000 : value) : Date.parse(value) / 1000;
}
function elapsedDuration(seconds) {
  return seconds < 60 ? seconds + "s" : seconds < 3600
    ? Math.floor(seconds / 60) + "m " + seconds % 60 + "s"
    : Math.floor(seconds / 3600) + "h " + Math.floor(seconds % 3600 / 60) + "m " + seconds % 60 + "s";
}
// Clock skew between this device and the runtime can make the first
// computation after a wait closes regress by a moment; hold the shown value.
const TURN_ELAPSED_SKEW_SECONDS = 5;
// The elapsed-time row is the conversation's single live working indicator.
// The transcript's "Working…" placeholder appears only when this row cannot.
function turnElapsedTiming(detail = state.detail) {
  const work = detail?.work_thread;
  const running = work?.browser_session ? detail.running : ["running", "needs input"].includes(work?.status);
  const turns = detail?.thread?.turns || [];
  const turn = detail?.activeTurn ? turns.find(turn => turn.id === detail.activeTurn) : turns.at(-1);
  const terminal = ["completed", "failed", "interrupted"].includes(turn?.status);
  const currentId = detail?.activeTurn || turn?.id;
  const value = work?.browser_session
    ? turn?.startedAt ?? turn?.started_at ?? (currentId && currentId === work.turn_id ? work.turn_started_at : null)
    : work?.turn_started_at;
  const started = timestampSeconds(value);
  // The status reads "Needs input" while a request is open; active time is
  // not accruing, so the timer yields the slot instead of counting the wait.
  const waiting = !!detail?.requests?.length || work?.status === "needs input";
  const visible = !!state.selected && running && !terminal && !waiting && Number.isFinite(started);
  return {visible, work, turn, currentId, started};
}
function turnElapsedVisible(detail = state.detail) { return turnElapsedTiming(detail).visible; }
function renderTurnElapsed(now = Date.now() / 1000 - (state.runtimeClockOffset || 0)) {
  const element = $("turn-elapsed"), detail = state.detail;
  const {visible, work, turn, currentId, started} = turnElapsedTiming(detail);
  // A phone states work beneath the conversation title; the timer joins that
  // status instead of repeating "Working" beneath the transcript.
  const mobile = Boolean(state.mobileChat?.matches);
  const transport = state.transport?.status() || "connected";
  const connection = state.selected && globalThis.TurnWork?.activity(null, null, now, transport);
  const show = text => {
    const hidden = !(visible || connection) || mobile;
    if (element.hidden !== hidden) $("composer-tooltip").hidePopover?.();
    element.hidden = hidden;
    state.mobileChat?.elapsed?.(mobile && !connection ? text : "");
    state.mobileChat?.connection?.(mobile ? connection : "");
  };
  if (connection) {
    element.textContent = element.title = connection;
    show(connection);
    return;
  }
  if (!visible) {
    element.textContent = "";
    let summary = "";
    // A completion can arrive before the session clears its running flag.
    // Show the recorded duration on the phone, never a clock counting past it.
    if (mobile && state.selected && detail?.running && detail.activeTurn && turn?.status === "completed"
        && !detail.requests?.length && work?.status !== "needs input") {
      const ended = timestampSeconds(turn.completedAt ?? turn.completed_at);
      const duration = ended - started;
      if (Number.isFinite(duration) && duration >= 0)
        summary = "Finishing · " + elapsedDuration(Math.floor(duration));
    }
    show(summary);
    return;
  }
  if (detail.running && turn?.retryDiagnostic?.willRetry === true && turn.id === detail.activeTurn) {
    element.textContent = "Provider reconnecting…";
    element.title = "The provider is retrying this turn. Saved progress is retained.";
    show(element.textContent);
    return;
  }
  // The runtime accounts union wait intervals per exact turn (all providers).
  const wait = work.browser_session && currentId && work.execution?.turn_wait_turn_id === currentId ? work.execution : null;
  const waited = Math.max(0, Number(wait?.turn_wait_seconds) || 0);
  const openSince = wait?.turn_waiting_since == null ? NaN : timestampSeconds(wait.turn_waiting_since);
  const end = Number.isFinite(openSince) ? Math.min(now, openSince) : now;
  let seconds = Math.max(0, Math.floor(end - started - waited));
  const timerKey = (work.browser_session ? currentId : work.turn_id) || null, shown = state.turnElapsedShown;
  if (timerKey && shown?.key === timerKey && seconds < shown.seconds && shown.seconds - seconds <= TURN_ELAPSED_SKEW_SECONDS) seconds = shown.seconds;
  state.turnElapsedShown = {key: timerKey, seconds};
  const activity = globalThis.TurnWork?.activity(work, currentId, now) || "";
  const background = turn?.backgroundCommandCount > 0 ||
    (work.turn_health?.turn_id === currentId && work.turn_health?.background_commands > 0);
  const label = background ? "Waiting for background command" : activity || (turn?.retryObserved ? "Elapsed" : "Working");
  element.textContent = label.startsWith("No provider output") ? label : label + " · " + elapsedDuration(seconds);
  show(element.textContent);
  const excluded = Math.floor(waited);
  element.title = turn?.retryObserved ? "Elapsed turn time includes provider retries and may include computer sleep; it is not continuous execution time."
    : !work.browser_session ? "Time since the current turn started, including time waiting for input"
    : "Active working time in the current turn, excluding time waiting for your input" +
      (excluded >= 1 ? " (" + elapsedDuration(excluded) + " excluded)" : "");
}
function renderQueuedMessages() {
  const area = $("queued-messages"), id = state.selected;
  const items = state.detail?.queuedMessages || [];
  area.hidden = !items.length;
  area.replaceChildren();
  if (!items.length) return;
  area.append(node("strong", "Queued for after this turn"));
  const archived = state.detail?.work_thread?.attention === "archived";
  const change = body => action(async () => {
    await api(sessionPath(id) + "/queue", body);
    if (state.selected === id) await refreshDetail();
    await refreshList();
  });
  for (const item of items) {
    const row = node("div", null, "queued-message");
    row.append(node("p", item.message));
    if (item.images?.length) ChatImageAttachments.appendPreviews(document, row, item.images);
    if (item.error) row.append(node("small", item.error, "queued-error"));
    const cancel = node("button", "Remove", "quiet"); cancel.type = "button";
    cancel.disabled = state.detailRefreshing || archived || item.state === "sending";
    cancel.setAttribute("aria-label", "Remove queued message: " + (item.message.slice(0, 80) || "Attached images"));
    cancel.onclick = () => change({action: "cancel", id: item.id});
    row.append(cancel); area.append(row);
  }
  if (items.some(item => item.state === "paused")) {
    const resume = node("button", "Resume queue", "quiet"); resume.type = "button";
    resume.disabled = state.detailRefreshing || archived;
    resume.onclick = () => change({action: "resume"});
    area.append(resume);
  }
}
function threadMoveUnavailable(thread, {inbox = false} = {}) {
  if (!thread?.browser_session) return "Only app conversations can change working directories.";
  if (!["codex", "claude"].includes(thread.client)) return "This provider requires a new conversation in the destination directory.";
  if (thread.attention === "archived") return "Reopen the thread before moving it.";
  if (thread.turn_active || ["running", "needs input"].includes(thread.status))
    return inbox ? "Wait for this turn to finish." : "Wait for this turn to finish before moving the thread.";
  return "";
}
function itemText(item) { return TurnWork.itemText(item); }
function messageTimestamp(item, turn) {
  const date = value => {
    if (value == null || value === "" || typeof value === "boolean") return null;
    const result = new Date(typeof value === "number" ? (value > 1e12 ? value : value * 1000) : value);
    return Number.isFinite(result.getTime()) ? result : null;
  };
  for (const value of [item.timelineAt, item.createdAt, item.created_at, item.timestamp]) {
    const recorded = date(value);
    if (recorded) return {date: recorded, label: "Message recorded"};
  }
  // Legacy transcripts may retain only turn boundaries. Do not assign a
  // turn's start to later steering messages or its end to earlier commentary.
  const messages = (turn.items || []).filter(entry => entry.type === "userMessage" || entry.type === "agentMessage");
  if (item.type === "userMessage" && messages[0] === item) {
    const started = date(turn.startedAt ?? turn.started_at);
    if (started) return {date: started, label: "Turn started"};
  }
  if (item.type === "agentMessage" && messages.at(-1) === item && ["completed", "failed", "interrupted"].includes(turn.status)) {
    const ended = date(turn.completedAt ?? turn.completed_at);
    if (ended) return {date: ended, label: "Turn ended"};
  }
  return null;
}
let messageTimeFormats;
function messageTimeLabel(item, turn) {
  const timing = messageTimestamp(item, turn);
  if (!timing) return node("span", "Time unavailable", "message-time");
  messageTimeFormats ||= {
    label: new Intl.DateTimeFormat([], {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"}),
    title: new Intl.DateTimeFormat([], {year: "numeric", month: "long", day: "numeric", hour: "numeric",
      minute: "2-digit", second: "2-digit", timeZoneName: "short"}),
  };
  const label = node("time", messageTimeFormats.label.format(timing.date), "message-time");
  label.dateTime = timing.date.toISOString();
  label.title = timing.label + " · " + messageTimeFormats.title.format(timing.date);
  return label;
}
// A message's time and its Copy control share one quiet row beneath the message.
function messageFooter(time, text) {
  const footer = node("div", null, "message-footer");
  footer.append(time);
  const copy = globalThis.ResponseActions?.messageCopy(document, text);
  if (copy) footer.append(copy);
  return footer;
}
function forkRelations(work) {
  const relations = [];
  if (work?.forked_from) relations.push({label: "Forked from", thread: work.forked_from, turnId: work.forked_from_turn_id, createdAt: work.created_at});
  for (const thread of work?.forked_sessions || []) relations.push({label: "Forked session", thread, turnId: thread.forked_from_turn_id, createdAt: thread.created_at});
  return relations;
}
function forkBoundary(relation, turns) {
  if (!relation.turnId) return -1;
  const index = turns.findIndex(turn => turn.id === relation.turnId);
  if (index >= 0) return index;
  // Native history can restore different turn IDs. The child's creation time
  // still separates inherited history from turns started after the fork.
  const timestamp = value => {
    if (value == null || value === "" || typeof value === "boolean") return NaN;
    return typeof value === "number" ? (value > 1e12 ? value / 1000 : value) : Date.parse(value) / 1000;
  };
  const created = timestamp(relation.createdAt);
  if (Number.isFinite(created)) {
    const starts = turns.map(turn => timestamp(turn.startedAt ?? turn.started_at));
    const next = starts.findIndex(start => start > created);
    if (next >= 0) return next - 1;
    if (starts.some(Number.isFinite)) return turns.length - 1;
  }
  return null;
}
function forkLink(thread) {
  const link = node("a", thread.title);
  link.href = "#" + encodeURIComponent(thread.thread_id);
  link.onclick = event => {
    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault(); action(() => select(thread.thread_id));
  };
  return link;
}
function forkLinks(work) {
  const links = node("div", null, "fork-links");
  for (const relation of forkRelations(work)) {
    const row = node("p");
    row.append(relation.label + " ", forkLink(relation.thread)); links.append(row);
  }
  return links;
}
function forkMarker(relation) {
  const marker = node("p", null, "fork-marker");
  marker.append(node("span", relation.label + " "), forkLink(relation.thread));
  return marker;
}
function timelineDisclosures() {
  const entry = conversationEntry(state.selected);
  if (!entry.disclosures) {
    try { entry.disclosures = new Set(JSON.parse(sessionStorage.getItem("timeline-disclosures:" + state.selected) || "[]")); }
    catch { entry.disclosures = new Set(); }
  }
  return entry.disclosures;
}
function rememberDisclosure(detail, open, thread = state.selected) {
  if (detail.open) open.add(detail.dataset.id); else open.delete(detail.dataset.id);
  try { sessionStorage.setItem("timeline-disclosures:" + thread, JSON.stringify([...open])); }
  catch { /* Expansion still survives updates when storage is unavailable. */ }
}
// A sent message appears on Enter, before the backend answers. It reads
// "Sending…" until acceptance and stays until the conversation shows the
// provider's own copy; a rejected message stays visibly marked as not sent.
class OutgoingMessages {
  constructor({itemText}) {
    this.itemText = itemText;
    this.threads = new Map();
    this.sequence = 0;
    this.transferStates = new Map();
    this.pendingTransferCounts = new Map();
    this.acceptedRequests = new Map();
    this.consumedItems = new Map();
  }

  list(id) { return this.threads.get(id) || []; }

  // Retain reconciliation evidence across echo lifetimes, but only for cached
  // conversations or unresolved input. Reopening restores durable receipts.
  release(id) {
    if (this.list(id).length) return;
    this.consumedItems.delete(id);
    this.acceptedRequests.delete(id);
  }

  // Dispatcher requests settle by their durable request ID; other messages
  // settle when a user message that was not already present carries the text.
  add(id, {text, images = 0, requestId = null, submissionId = null, detail = null, transfer = false, preserveFailures = false}) {
    const existing = submissionId && this.list(id).find(entry => entry.submissionId === submissionId);
    if (existing) {
      existing.status = "sending"; existing.error = "";
      return existing;
    }
    const known = new Set();
    for (const turn of detail?.thread?.turns || []) {
      for (const item of turn.items || []) if (item.type === "userMessage") known.add(item.id);
    }
    const entry = {key: "outgoing-" + ++this.sequence, text, images, match: text.trim(),
      requestId, submissionId, known, status: "sending", error: "", transfer};
    this.threads.set(id, [...this.list(id).filter(item => preserveFailures || transfer || item.transfer || item.status !== "failed"), entry]);
    return entry;
  }

  accepted(entry) { if (!entry.transfer) entry.status = "sent"; }

  // The runtime queued the message instead of sending it (for example during
  // compaction); its queued row represents it until it is sent.
  withdraw(id, entry) { this.threads.set(id, this.list(id).filter(item => item !== entry)); }

  // A completed composer receipt is an acknowledgement, not a provider item.
  // Keep it separate from history until the canonical item follows its anchor.
  confirm(id, records) {
    if (!Array.isArray(records)) return false;
    const seen = this.acceptedRequests.get(id) || new Set();
    this.acceptedRequests.set(id, seen);
    let changed = false;
    for (const record of records) {
      if (record?.threadId !== id || typeof record.requestId !== "string" || !record.requestId ||
          typeof record.turnId !== "string" || !record.turnId || typeof record.message !== "string" ||
          !Number.isInteger(record.imageCount) || record.imageCount < 0 ||
          (record.afterItemId !== null && typeof record.afterItemId !== "string") || seen.has(record.requestId)) continue;
      seen.add(record.requestId);
      const entry = this.list(id).find(row => row.submissionId === record.requestId) ||
        this.add(id, {text: record.message, images: record.imageCount, submissionId: record.requestId, preserveFailures: true});
      entry.acceptance = record;
      entry.needsHistoryBaseline = false;
      entry.status = "sent";
      changed = true;
    }
    return changed;
  }

  // A native timeline item and a coordinator-transfer receipt have distinct
  // identities. Update local and remote copies of one intake by its request ID.
  transfers(id, records, detail) {
    if (!Array.isArray(records) || !records.length) return false;
    const states = this.transferStates.get(id) || new Map();
    this.transferStates.set(id, states);
    let changed = false;
    for (const record of records) {
      if (!record || record.threadId !== id || typeof record.requestId !== "string" || !record.requestId ||
          typeof record.message !== "string" || !["queued", "uncertain", "committed", "failed"].includes(record.state)) continue;
      const previous = states.get(record.requestId);
      if (previous === record.state || previous === "committed" || previous === "failed" ||
          (previous === "uncertain" && record.state === "queued")) continue;
      const wasPending = previous === "queued" || previous === "uncertain";
      const isPending = record.state === "queued" || record.state === "uncertain";
      if (isPending !== wasPending) {
        const count = (this.pendingTransferCounts.get(id) || 0) + (isPending ? 1 : -1);
        if (count) this.pendingTransferCounts.set(id, count);
        else this.pendingTransferCounts.delete(id);
      }
      states.set(record.requestId, record.state);
      let entry = this.list(id).find(row => row.submissionId === record.requestId);
      // A new or reconnected window uses ordinary history for past deliveries.
      if (!entry && record.state === "committed") continue;
      entry ||= this.add(id, {submissionId: record.requestId, text: record.message, images: record.imageCount || 0,
        detail, transfer: true});
      entry.transfer = true;
      entry.transferSequence = record.sequence;
      entry.transferReceipt = record;
      // An SSE receipt can precede the first history snapshot for this thread.
      if (!detail && entry.status === "sending") entry.needsHistoryBaseline = true;
      entry.status = {queued: "queued", uncertain: "uncertain", committed: "sent", failed: "failed"}[record.state];
      if (entry.status === "failed") entry.error = record.reason === "request_id_conflict"
        ? "This request ID was already used." : "The backend rejected the message.";
      changed = true;
    }
    if (changed) {
      const entries = this.list(id);
      const ordered = entries.filter(entry => entry.transfer).sort((a, b) => a.transferSequence - b.transferSequence);
      let next = 0;
      this.threads.set(id, entries.map(entry => entry.transfer ? ordered[next++] : entry));
    }
    return changed;
  }

  rejected(entry, message) { entry.status = "failed"; entry.error = message; }

  // The provider's copy also settles a message whose acceptance reply is still
  // in flight: its stream event can arrive first.
  settle(id, detail) {
    this.confirm(id, detail?.acceptedMessages);
    const entries = this.list(id);
    if (!entries.length || !detail) return;
    const consumed = this.consumedItems.get(id) || new Map();
    this.consumedItems.set(id, consumed);
    const positions = new Map();
    const messages = (detail.thread?.turns || []).flatMap(turn => {
      const items = (turn.items || []).filter(item => item.type === "userMessage");
      positions.set(turn.id, new Map(items.map((item, index) => [item.id, index])));
      return items.map(item => ({...item, turnId: turn.id}));
    });
    const remaining = entries.filter(entry => {
      if (entry.needsHistoryBaseline) {
        // A cold window may already contain older identical messages. Never
        // count its initial history as evidence of a new delivery.
        if (entry.status === "sent" && detail.transferReadSource === "serving") return false;
        for (const item of messages) entry.known.add(item.id);
        entry.needsHistoryBaseline = false;
      }
      if (entry.status === "failed" || (entry.transfer && (entry.status !== "sent" || detail.transferReadSource === "saved")) ||
          (entry.submissionId && entry.status === "sending")) return true;
      if (entry.requestId) return !(detail.dispatchRequests || []).some(request => request.request_id === entry.requestId);
      const match = messages.find(item => {
        if (entry.known.has(item.id) || consumed.get(item.turnId)?.has(item.id)) return false;
        if (entry.acceptance) {
          if (item.turnId !== entry.acceptance.turnId) return false;
          const anchor = entry.acceptance.afterItemId;
          const indices = positions.get(item.turnId);
          if (anchor !== null && (!indices.has(anchor) || indices.get(item.id) <= indices.get(anchor))) return false;
        }
        const images = (item.content || []).filter(part => ["image", "localImage"].includes(part.type)).length;
        if (images !== entry.images) return false;
        const raw = this.itemText({...item, content: (item.content || []).filter(part => part.type === "text")});
        const text = (globalThis.ThreadMentions?.displayMessage(raw).text ?? raw).trim();
        return text === entry.match || !!entry.match && text.endsWith("\n\n" + entry.match);
      });
      if (!match) return true;
      // Each provider message consumes one echo, including across repeated
      // snapshots and receipts arriving after an earlier echo was removed.
      const turnItems = consumed.get(match.turnId) || new Set();
      turnItems.add(match.id);
      consumed.set(match.turnId, turnItems);
      if (entry.submissionId) {
        // A gateway acknowledgement can settle the sender's echo before the
        // completed receipt event arrives. That event is the same submission.
        const accepted = this.acceptedRequests.get(id) || new Set();
        accepted.add(entry.submissionId);
        this.acceptedRequests.set(id, accepted);
      }
      for (const pending of entries) if (!pending.acceptance || pending.acceptance.turnId === match.turnId) pending.known.add(match.id);
      return false;
    });
    if (remaining.length) this.threads.set(id, remaining); else this.threads.delete(id);
  }

  node(document, entry) {
    const message = document.createElement("article");
    message.className = "message user outgoing";
    message.dataset.outgoing = entry.key;
    message.dataset.status = entry.status;
    message.setAttribute("aria-label", "You");
    const body = document.createElement("div");
    body.className = "text";
    body.textContent = entry.text;
    if (entry.images) {
      const images = document.createElement("p");
      images.className = "outgoing-images";
      images.textContent = entry.images === 1 ? "1 image" : entry.images + " images";
      body.append(images);
    }
    const status = document.createElement("span");
    status.className = "message-time outgoing-status";
    status.setAttribute("role", "status");
    const statusText = {sent: "Sent", sending: "Sending…", queued: "Queued during update",
      uncertain: "Delivery unconfirmed · Check the conversation before sending again.", failed: "Not sent · " + entry.error};
    status.textContent = statusText[entry.status];
    // The status takes the time's place beside Copy; a message that did not send can be copied and sent again.
    const footer = document.createElement("div");
    footer.className = "message-footer";
    footer.append(status);
    const copy = globalThis.ResponseActions?.messageCopy(document, entry.text || "");
    if (copy) footer.append(copy);
    message.append(body, footer);
    return message;
  }

  append(document, container, id) {
    for (const entry of this.list(id)) container.append(this.node(document, entry));
  }

  // Show a change in place, without rebuilding the conversation.
  update(document, timeline, id, detail) {
    this.settle(id, detail);
    for (const old of timeline.querySelectorAll("article[data-outgoing]")) old.remove();
    if (this.list(id).length) timeline.querySelector(":scope > p.empty:only-child")?.remove();
    this.append(document, timeline, id);
  }
}
// The normal provider stream invalidates these private, thread-scoped reads.
class UpdateSubmissionChanges {
  constructor({load, receive}) {
    this.load = load;
    this.receive = receive;
    this.cursors = new Map();
    this.selection = null;
  }

  select(id) {
    if (this.selection?.id === id) return;
    if (this.selection) {
      clearTimeout(this.selection.retryTimer);
      this.selection.controller?.abort();
    }
    this.selection = id && id !== "new-session" ? {id, dirty: false, retries: 0} : null;
    this.refresh();
  }

  invalidate(watchKeys) {
    if (this.selection?.watchKey && Array.isArray(watchKeys) && !watchKeys.includes(this.selection.watchKey)) return;
    return this.refresh();
  }

  refresh(retry = false) {
    const selected = this.selection;
    if (!selected) return;
    clearTimeout(selected.retryTimer);
    selected.retryTimer = null;
    if (!retry) selected.retries = 0;
    selected.dirty = true;
    if (!selected.pending) selected.pending = this.read(selected).finally(() => {
      selected.pending = null;
      if (this.selection === selected && selected.dirty && !selected.retryTimer) this.refresh();
    });
    return selected.pending;
  }

  async read(selected) {
    while (selected === this.selection && selected.dirty) {
      selected.dirty = false;
      const cursor = this.cursors.get(selected.id) || 0;
      const controller = selected.controller = new AbortController();
      const deadline = setTimeout(() => controller.abort(), 6000);
      try {
        const page = await this.load(selected.id, cursor, controller.signal);
        if (this.selection !== selected) return;
        if (page?.threadId !== selected.id || !Array.isArray(page.submissions) ||
            !Number.isSafeInteger(page.cursor) || page.cursor < cursor || typeof page.more !== "boolean" ||
            ((page.more || page.submissions.length) && page.cursor === cursor)) {
          throw new Error("Invalid update receipt page.");
        }
        selected.watchKey = page.watchKey;
        this.receive(selected.id, page.submissions);
        this.cursors.set(selected.id, page.cursor);
        selected.retries = 0;
        selected.dirty ||= page.more;
      } catch (error) {
        // A transient failure can consume the notification for this revision.
        // Retry that read only; idle windows do not poll.
        selected.dirty = false;
        if (this.selection === selected && selected.retries < 3 &&
            (error.status == null || error.status >= 500)) {
          selected.retryTimer = setTimeout(() => this.refresh(true), 500 * 2 ** selected.retries++);
        }
        return;
      } finally {
        clearTimeout(deadline);
        selected.controller = null;
      }
    }
  }
}
const TIMELINE_WINDOW_TURNS = 40;
// Read this conversation's complete history once. A failed read keeps the
// recent view and the control, so the reader can retry.
async function loadCompleteHistory(button, loadingText) {
  const id = state.selected, entry = conversationEntry(id), text = button.textContent;
  entry.completeHistory = true;
  button.disabled = true; button.textContent = loadingText;
  try {
    await entry.pending?.catch(() => {}); // A read already in flight may carry only the recent view.
    if (state.selected === id) await refreshDetail();
  } catch (error) {
    button.disabled = false; button.textContent = text;
    showError(error);
  }
}
function earlierTurnsControl(count) {
  const button = node("button", "Show " + count + " earlier " + (count === 1 ? "turn" : "turns"), "quiet timeline-earlier");
  button.type = "button";
  button.onclick = async () => {
    // Keep the reader's place while earlier turns are inserted above it.
    const el = $("timeline"), fromBottom = el.scrollHeight - el.scrollTop;
    const id = state.selected, entry = conversationEntry(id);
    const beforeSeq = state.detail?.thread?.beforeSeq;
    if (typeof api === "function" && typeof sessionPath === "function" && Number.isInteger(beforeSeq) && beforeSeq > 0) {
      const label = button.textContent;
      button.disabled = true; button.textContent = "Loading earlier turns…";
      try {
        await entry.pending?.catch(() => {});
        const page = state.config?.compositeOpen
          ? await api("conversations/" + encodeURIComponent(id) + "/open?before_seq=" + encodeURIComponent(beforeSeq) + "&limit=40")
          : await api(sessionPath(id) + "?before_seq=" + encodeURIComponent(beforeSeq) + "&limit=40", undefined,
              {headers: {"X-Agent-Coord-History-View": "recent"}});
        if (state.selected === id && state.detail?.thread) {
          const older = page.thread?.turns || [];
          const existingIds = new Set((state.detail.thread.turns || []).map(t => t.id).filter(Boolean));
          const uniqueOlder = older.filter(t => !t.id || !existingIds.has(t.id));
          state.detail.thread.turns = [...uniqueOlder, ...(state.detail.thread.turns || [])];
          state.detail.thread.earlierTurns = page.thread?.earlierTurns || 0;
          if (page.thread?.beforeSeq != null) state.detail.thread.beforeSeq = page.thread.beforeSeq;
          else delete state.detail.thread.beforeSeq;
          entry.allTurns = true;
          if (state.detail.coordinationMessagesWindowed && typeof refreshAgentMessages === "function") {
            refreshAgentMessages().catch(() => {});
          }
          renderTimeline();
        }
      } catch (error) {
        button.disabled = false; button.textContent = label;
        showError(error);
        return;
      }
    } else {
      entry.allTurns = true;
      if (state.detail?.thread?.earlierTurns) await loadCompleteHistory(button, "Loading earlier turns…");
      else renderTimeline();
    }
    if (state.timelineScroll) state.timelineScroll.restore(el.scrollHeight - fromBottom);
    else el.scrollTop = el.scrollHeight - fromBottom;
  };
  return button;
}
// A command can print tens of megabytes. Like the server, keep the beginning
// and the recent end of its output with the count of characters omitted, so
// streaming costs bounded memory and each repaint copies a bounded string.
const OUTPUT_HEAD_CHARACTERS = 16384, OUTPUT_TAIL_CHARACTERS = 49152, OUTPUT_TRIM_CHARACTERS = 16384;
function outputOmissionNotice(characters) { return "\n\n[" + characters.toLocaleString("en-US") + " characters omitted]\n\n"; }
// Counts and slices use Unicode code points, as the server does.
function codePointLength(text) {
  let count = text.length;
  for (let index = 0; index < text.length - 1; index++) {
    const code = text.charCodeAt(index);
    if (code >= 0xD800 && code <= 0xDBFF) {
      const next = text.charCodeAt(index + 1);
      if (next >= 0xDC00 && next <= 0xDFFF) { count--; index++; }
    }
  }
  return count;
}
function leadingCodePoints(text, count) {
  let index = 0;
  for (let seen = 0; seen < count && index < text.length; seen++) {
    const code = text.charCodeAt(index);
    index += code >= 0xD800 && code <= 0xDBFF && index + 1 < text.length ? 2 : 1;
  }
  return text.slice(0, index);
}
function trailingCodePoints(text, count) {
  let index = text.length;
  for (let seen = 0; seen < count && index > 0; seen++) {
    const code = text.charCodeAt(index - 1);
    index -= code >= 0xDC00 && code <= 0xDFFF && index > 1 ? 2 : 1;
  }
  return text.slice(index);
}
// Per item: the UTF-16 length of the display last produced here, its code
// point count, and where its omission notice starts. A display replaced by
// the server has another length and is measured again once.
const outputMeasures = new WeakMap();
function appendCommandOutput(item, delta) {
  const output = item.aggregatedOutput || "", retention = item.outputRetention;
  let measure = outputMeasures.get(item);
  if (measure && measure.length !== output.length) measure = null;
  const added = codePointLength(delta);
  if (!retention?.omittedCharacters) {
    const characters = (measure ? measure.characters : codePointLength(output)) + added;
    const limit = OUTPUT_HEAD_CHARACTERS + OUTPUT_TAIL_CHARACTERS;
    if (characters <= limit) {
      item.aggregatedOutput = output + delta;
      outputMeasures.set(item, {length: item.aggregatedOutput.length, characters});
      return;
    }
    const combined = output + delta, omitted = characters - limit;
    const head = leadingCodePoints(combined, OUTPUT_HEAD_CHARACTERS);
    item.aggregatedOutput = head + outputOmissionNotice(omitted) + trailingCodePoints(combined, OUTPUT_TAIL_CHARACTERS);
    item.outputRetention = {characters, headCharacters: OUTPUT_HEAD_CHARACTERS,
      tailCharacters: OUTPUT_TAIL_CHARACTERS, omittedCharacters: omitted};
    outputMeasures.set(item, {length: item.aggregatedOutput.length, characters, headLength: head.length});
    return;
  }
  const notice = outputOmissionNotice(retention.omittedCharacters);
  // The notice follows exactly headCharacters code points; output text that
  // happens to contain a notice is never mistaken for it.
  const at = measure?.headLength ?? leadingCodePoints(output, retention.headCharacters).length;
  if (output.slice(at, at + notice.length) !== notice) {
    // An abridged display (such as a compact row) cannot be continued in place:
    // it becomes a notice and its most recent characters, described exactly.
    const combined = output + delta, shownCharacters = (measure ? measure.characters : codePointLength(output)) + added;
    const tailCharacters = Math.min(shownCharacters, OUTPUT_TAIL_CHARACTERS);
    const characters = retention.characters + added, omitted = Math.max(0, characters - tailCharacters);
    item.aggregatedOutput = outputOmissionNotice(omitted) + trailingCodePoints(combined, tailCharacters);
    item.outputRetention = {...retention, characters, headCharacters: 0, tailCharacters, omittedCharacters: omitted};
    outputMeasures.set(item, {length: item.aggregatedOutput.length, characters, headLength: 0});
    return;
  }
  let tail = output.slice(at + notice.length) + delta, tailCharacters = retention.tailCharacters + added;
  let omitted = retention.omittedCharacters;
  // The tail is trimmed back once it exceeds its share by a margin, so trimming is amortized.
  if (tailCharacters > OUTPUT_TAIL_CHARACTERS + OUTPUT_TRIM_CHARACTERS) {
    tail = trailingCodePoints(tail, OUTPUT_TAIL_CHARACTERS);
    omitted += tailCharacters - OUTPUT_TAIL_CHARACTERS;
    tailCharacters = OUTPUT_TAIL_CHARACTERS;
  }
  item.aggregatedOutput = output.slice(0, at) + outputOmissionNotice(omitted) + tail;
  item.outputRetention = {...retention, characters: retention.characters + added, tailCharacters, omittedCharacters: omitted};
  outputMeasures.set(item, {length: item.aggregatedOutput.length, characters: retention.characters + added, headLength: at});
}
function storedOutputControl(item, turn) {
  const retention = item.outputRetention;
  if (retention?.storedBytes == null || !retention.storedSha256 || item.id == null || turn?.id == null || !state.selected) return null;
  const megabytes = retention.storedBytes / 1048576;
  const size = megabytes >= 1 ? megabytes.toFixed(1) + " MB" : Math.max(1, Math.round(retention.storedBytes / 1024)) + " KB";
  const link = node("a", "Download complete output (" + size + ")", "quiet tool-complete");
  link.href = base + sessionPath(state.selected) + "/turns/" + encodeURIComponent(turn.id) + "/items/" + encodeURIComponent(item.id) + "/output";
  link.download = "command-output.txt";
  return link;
}
function hydrateDeferredTurnWork(threadId, turnId) {
  if (typeof api !== "function" || typeof sessionPath !== "function" || !threadId || !turnId) return;
  const entry = conversationEntry(threadId);
  const loading = entry.loadingTurns ||= new Map();
  if (loading.has(turnId)) return loading.get(turnId);
  (entry.deferredWorkErrors ||= new Map()).delete(turnId);
  const request = api(sessionPath(threadId) + "/turns/" + encodeURIComponent(turnId) + "/full")
    .then(response => {
      const fullTurn = response?.turn;
      if (!fullTurn) return;
      const hydrated = entry.hydratedTurns ||= new Map();
      hydrated.delete(turnId);
      hydrated.set(turnId, fullTurn);
      while (hydrated.size > 16) hydrated.delete(hydrated.keys().next().value);
      for (const targetDetail of new Set([entry.detail, state.selected === threadId ? state.detail : null])) {
        const turns = targetDetail?.thread?.turns;
        if (!Array.isArray(turns)) continue;
        const index = turns.findIndex(t => t.id === turnId);
        if (index >= 0) turns[index] = {...turns[index], items: fullTurn.items};
      }
      entry.nodes = null;
      if (state.selected === threadId) renderTimeline();
    })
    .catch(error => {
      (entry.deferredWorkErrors ||= new Map()).set(turnId, error?.message || "Could not load tool calls.");
      entry.nodes = null;
      if (state.selected === threadId) renderTimeline();
    })
    .finally(() => { loading.delete(turnId); });
  loading.set(turnId, request);
  return request;
}
function completeOutputControl(turn) {
  const button = node("button", "Show full output", "quiet tool-complete");
  button.type = "button";
  button.onclick = async () => {
    const id = state.selected;
    const turnId = turn?.id;
    if (typeof api === "function" && typeof sessionPath === "function" && turnId) {
      const label = button.textContent;
      button.disabled = true; button.textContent = "Loading full output…";
      try {
        const response = await api(sessionPath(id) + "/turns/" + encodeURIComponent(turnId) + "/full");
        if (state.selected === id && response?.turn && state.detail?.thread?.turns) {
          const index = state.detail.thread.turns.findIndex(t => t.id === turnId);
          if (index >= 0) state.detail.thread.turns[index] = response.turn;
          renderTimeline();
        }
      } catch (error) {
        button.disabled = false; button.textContent = label;
        showError(error);
      }
      return;
    }
    return loadCompleteHistory(button, "Loading full output…");
  };
  return button;
}
function activeRetry(detail) {
  const turn = detail?.thread?.turns?.find(turn => turn.id === detail.activeTurn);
  return detail?.running && turn?.status === "inProgress" && turn.retryDiagnostic?.willRetry === true
    && turn.retryDiagnostic.turnId === detail.activeTurn ? turn.retryDiagnostic : null;
}
async function reviewFailedProgress(threadId, turnId) {
  if ((state.reviewingFailure ||= new Set()).has(threadId)) return;
  state.reviewingFailure.add(threadId); renderTimeline();
  try {
    const detail = await api(sessionPath(threadId) + "/review-failed-turn", {turnId});
    if (state.selected !== threadId || state.detail?.running || detail.running
        || state.detail?.thread?.turns?.at(-1)?.id !== turnId || detail.thread.turns.at(-1)?.id !== turnId) return;
    state.detail = detail; conversationEntry(threadId).detail = detail;
    state.failureContinuation = {threadId, turnId};
    if (!$("message").value.trim()) {
      $("message").value = "Inspect the saved progress and tool results from the failed turn. Verify ambiguous external actions by their operation IDs before repeating them, then continue the unfinished work.";
      persistentConversationCache.saveDraft(threadId, $("message").value);
    }
    renderTimeline(); renderStatus(); $("message").focus();
  } catch (error) { showError(error); }
  finally { state.reviewingFailure.delete(threadId); if (state.selected === threadId) renderTimeline(); }
}
// Background nodes of one turn: everything it rendered except the user's own
// words and, unless the agent finished silently, the agent's replies.
function markBackgroundNodes(fragment, firstNode, turn, turns, description, backgroundOf) {
  if (!description) return;
  const trigger = (turn.items || []).find(item => item.type === "userMessage");
  const triggerKey = trigger ? String(trigger.id || "search-item-" + (turn.items || []).indexOf(trigger)) : null;
  const marked = {...description, key: "turn:" + (turn.id ?? turns.indexOf(turn)),
    at: trigger ? messageTimestamp(trigger, turn)?.date : null};
  for (let index = firstNode; index < fragment.childNodes.length; index++) {
    const child = fragment.childNodes[index];
    const classes = child.classList;
    if (classes?.contains("message") && classes.contains("agent") && !description.silent) continue;
    if (classes?.contains("message") && classes.contains("user") && child.dataset?.searchItem !== triggerKey) continue;
    backgroundOf.set(child, marked);
  }
}
let backgroundTimeFormat = null;
// Consecutive background nodes become one quiet disclosure row; opening it
// shows them exactly as an unfolded timeline would.
function foldBackgroundActivity(fragment, backgroundOf, conversation, open) {
  const nodes = [...fragment.childNodes];
  const runs = BackgroundActivity.runs(nodes, child => backgroundOf.get(child));
  if (!runs.some(run => run.members)) return;
  const previous = conversation.backgroundNodes || new Map(), current = new Map();
  backgroundTimeFormat ||= new Intl.DateTimeFormat([], {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"});
  const result = runs.map(run => {
    if (run.node) return run.node;
    const id = "background:" + run.members[0].description.key;
    const summary = BackgroundActivity.runSummary(run.members);
    const row = previous.get(id) || node("details", null, "background-activity");
    if (!previous.has(id)) { row.dataset.id = id; row.open = open.has(id); }
    row.dataset.kind = summary.kind;
    current.set(id, row);
    const header = node("summary", null, "background-activity-summary");
    const icon = node("span", null, "background-icon");
    icon.dataset.kind = summary.kind;
    icon.setAttribute("aria-hidden", "true");
    header.append(icon, node("span", summary.title, "background-activity-title"));
    if (summary.detail) header.append(node("span", summary.detail, "background-activity-detail"));
    const at = run.members.map(member => member.description.at).filter(date => date && !Number.isNaN(date.getTime())).at(-1);
    if (at) {
      const time = node("time", backgroundTimeFormat.format(at), "message-time");
      time.dateTime = at.toISOString();
      header.append(time);
    }
    header.setAttribute("aria-label", [summary.title, summary.detail].filter(Boolean).join(" · ") + ". Background activity");
    row.replaceChildren(header, ...run.members.map(member => member.node));
    return row;
  });
  conversation.backgroundNodes = current;
  if (Array.isArray(fragment.childNodes)) fragment.childNodes = result;
  else fragment.replaceChildren(...result);
}
function renderTimeline() {
  if (state.responseActions?.deferRender(state.selected, renderTimeline)) return;
  if (state.timelineRender) { clearTimeout(state.timelineRender.timer); state.timelineRender = null; }
  // A hidden window (occluded, minimized or on a sleeping display) shows nothing.
  // Rebuilding the displayed conversation there for every streamed event only
  // allocated memory for hours; it repaints once when the window is shown.
  if (document.hidden && state.timelineThread === state.selected) { state.timelineStale = true; return; }
  state.timelineStale = false;
  const el = $("timeline");
  const askMarkerFocus = document.activeElement?.classList.contains("ask-timeline-marker") ? document.activeElement : null;
  const atBottom = state.timelineScroll?.beforeRender() ?? (el.scrollHeight - el.scrollTop - el.clientHeight < 100);
  const open = timelineDisclosures();
  if (state.timelineThread === state.selected) {
    for (const detail of el.querySelectorAll("details[data-id]")) {
      if (detail.open) open.add(detail.dataset.id); else open.delete(detail.dataset.id);
    }
    try { sessionStorage.setItem("timeline-disclosures:" + state.selected, JSON.stringify([...open])); }
    catch { /* Expansion still survives updates when storage is unavailable. */ }
  }
  state.timelineThread = state.selected;
  const fragment = globalThis.ResponseActions?.buffer() || document.createDocumentFragment();
  if (state.detail?.transferReadSource === "saved") {
    const notice = node("p", "Showing saved conversation during update.", "empty");
    notice.setAttribute("role", "status");
    fragment.append(notice);
  }
  if (state.detail?.thread.historyUnavailable) {
    const notice = node("p", "Conversation history couldn’t be fully loaded. Reload to try again.", "empty");
    notice.setAttribute("role", "status");
    fragment.append(notice);
  }
  const messages = (state.detail?.coordinationMessages || []).filter(message => !message.thread_id?.startsWith("event:review:"));
  const sourceTurns = globalThis.ReviewUI ? ReviewUI.turns(state.detail?.thread.turns || [], state.detail?.reviews || [], state.selected) : state.detail?.thread.turns || [];
  const turns = globalThis.DispatchUI && (state.detail?.work_thread?.dispatcher || state.detail?.dispatchRequests?.length)
    ? DispatchUI.turns(sourceTurns, state.detail.dispatchRequests || []) : sourceTurns;
  const allEntries = messages.length ? AgentMessages.entries(turns, messages) : turns.map(turn => ({turn}));
  // A card keeps the exact delivery prompt its agent received; the prompt itself is not repeated as a user message.
  const deliveredPrompts = messages.length ? AgentMessages.deliveredPrompts(turns) : new Map();
  const titleOf = id => state.sessions?.find(thread => thread.thread_id === id)?.title ||
    messages.find(message => message.counterpart?.session_id === id)?.counterpart.title;
  const turnIndexes = new Map(turns.map((turn, index) => [turn, index]));
  const pendingForks = new Set(forkRelations(state.detail?.work_thread).map(relation =>
    ({...relation, boundary: forkBoundary(relation, turns)})));
  const appendForks = (boundary, remaining = false) => {
    for (const relation of pendingForks) if (remaining || relation.boundary === boundary) {
      fragment.append(forkMarker(relation)); pendingForks.delete(relation);
    }
  };
  const workGroups = new Map();
  const conversation = conversationEntry(state.selected);
  // A long conversation first renders its latest turns: rendering every message
  // delayed opening it. Earlier turns render on request, or when a search
  // result or message link points into the conversation.
  // A target keeps every turn rendered after it has been shown.
  if (state.searchTarget?.thread === state.selected || state.messageTarget?.thread === state.selected) conversation.allTurns = true;
  const omitted = state.detail?.thread?.earlierTurns || 0;
  const hidden = conversation.allTurns ? 0 : Math.max(0, turns.length - TIMELINE_WINDOW_TURNS);
  const windowed = omitted > 0 || hidden > 0;
  const firstShown = windowed ? Math.max(0, allEntries.findIndex(entry => entry.turn === turns[hidden])) : 0;
  const entries = firstShown > 0 ? allEntries.slice(firstShown) : allEntries;
  if (windowed) {
    // Markers belong to their history, including when that history is hidden
    // or has not been loaded. The context panel retains every fork link.
    for (const relation of pendingForks) {
      if (relation.boundary !== null && relation.boundary < hidden || omitted > 0 && relation.boundary === null)
        pendingForks.delete(relation);
    }
    fragment.append(earlierTurnsControl(omitted + hidden));
  }
  appendForks(-1);
  const previousTools = conversation.toolNodes || new Map(), toolNodes = new Map();
  // Tool rows repaint up to every 50 ms while a turn streams. Serializing each
  // item per repaint cost tens of milliseconds in long histories with large tool
  // results. Event updates replace an item object and streaming deltas only
  // extend text and aggregatedOutput, so a content hash cached per object plus
  // those lengths identifies a changed row.
  const toolHashes = conversation.toolHashes ||= new WeakMap();
  const toolSignature = item => {
    let content = toolHashes.get(item);
    if (content === undefined) {
      const serialized = JSON.stringify(item);
      let hash = 0x811c9dc5;
      for (let index = 0; index < serialized.length; index++) hash = Math.imul(hash ^ serialized.charCodeAt(index), 0x01000193);
      content = (hash >>> 0).toString(36) + "." + serialized.length;
      toolHashes.set(item, content);
    }
    return content + ":" + (item.text?.length ?? -1) + ":" + (item.aggregatedOutput?.length ?? -1) + ":" + (item.outputRetention?.characters ?? -1);
  };
  const previousMessages = conversation.messageNodes || new Map(), messageNodes = new Map();
  // Background activity (wakes, deliveries, silent turns, compactions) folds
  // into rows when the thread asks for it; see background-activity.js.
  const collapseBackground = !!state.detail?.work_thread?.collapse_background_activity && !!globalThis.BackgroundActivity;
  const backgroundOf = new Map(), turnBackground = new Map();
  const describeBackground = turn => {
    if (!turnBackground.has(turn)) turnBackground.set(turn, BackgroundActivity.describeTurn(turn, {
      automatic: (item, owner) => AgentMessages.automaticPrompt(item, owner),
      label: prompt => AgentMessages.rowLabel(prompt, titleOf)}));
    return turnBackground.get(turn);
  };
  let previousMessageMinute = null;
  const client = state.detail?.work_thread?.client;
  const disclosureListeners = conversation.disclosureListeners ||= new WeakSet();
  for (const entry of entries) {
    if (entry.message) {
      const expandAbridged = entry.message.body_abridged && typeof refreshAgentMessages === "function"
        ? () => refreshAgentMessages().catch(() => {}) : null;
      const card = AgentMessages.card(document, entry.message, {open: openAgentMessage, expanded: open.has("agent-message:" + entry.message.id),
        prompt: deliveredPrompts.get(entry.message.id), titleOf, onExpandAbridged: expandAbridged});
      fragment.append(card);
      if (collapseBackground) backgroundOf.set(card, {key: "message:" + entry.message.id, kind: "coordination",
        title: (entry.message.direction === "sent" ? "Message to " : "Message from ") + (entry.message.counterpart?.title || "an agent"),
        detail: "", silent: false, at: new Date(entry.message.created_at * 1000)});
      continue;
    }
    const turn = entry.turn;
    const firstNode = fragment.childNodes.length;
    for (const item of entry.item ? [entry.item] : entry.end ? [] : turn.items || []) {
      if (item.type === "deferredTurnWork" && ["completed", "failed", "interrupted"].includes(turn.status)) {
        const group = TurnWork.workGroup(node, turn, turn.id || turns.indexOf(turn), TurnWork.counts(turn, item));
        group.open = open.has(group.dataset.id);
        const threadId = state.selected;
        const loadError = conversation.deferredWorkErrors?.get(turn.id);
        const statusNotice = node("p", loadError || "Loading tool calls…", "empty");
        statusNotice.setAttribute("role", "status");
        group.append(statusNotice);
        if (loadError && turn.id) {
          const retryButton = node("button", "Retry", "quiet tool-complete");
          retryButton.type = "button";
          retryButton.onclick = () => hydrateDeferredTurnWork(threadId, turn.id);
          group.append(retryButton);
        }
        if (turn.id) {
          group.onDisclosureOpen = () => hydrateDeferredTurnWork(threadId, turn.id);
          if (group.open) hydrateDeferredTurnWork(threadId, turn.id);
        }
        fragment.append(group);
        continue;
      }
      if (item.type === "reviewReceipt") {
        fragment.append(ReviewUI.card(document, item.review, {render: text => messageMarkdown.render(text),
          open: id => select(id).catch(showError), expanded: open.has("review:" + item.review.id)}));
        continue;
      }
      if (item.type === "dispatchReceipt") {
        fragment.append(DispatchUI.card(document, item.receipt, {open: id => select(id).catch(showError),
          dismiss: id => action(async () => { await api(sessionPath(state.selected) + "/dispatch", {id, action: "dismiss"}); await refreshDetail(); })}));
        continue;
      }
      const automatic = globalThis.AgentMessages?.automaticPrompt(item, turn);
      if (automatic && AgentMessages.represented(automatic, turn, messages)) continue;
      if (automatic) {
        // Runtime-generated prompts are system rows, not the user's words. Reuse
        // the row across streaming renders so an open popover stays open.
        const key = JSON.stringify(["automatic", turn.id ?? turns.indexOf(turn), item.id ?? (turn.items || []).indexOf(item)]);
        const time = messageTimeLabel(item, turn), signature = JSON.stringify([item, time.outerHTML]);
        const reused = previousMessages.get(key);
        const row = reused?.signature === signature ? reused.node : AgentMessages.promptRow(document, automatic, {time, titleOf});
        messageNodes.set(key, {signature, node: row});
        fragment.append(row);
        continue;
      }
      if (item.type === "userMessage" || item.type === "agentMessage") {
        const time = messageTimeLabel(item, turn);
        const minute = time.dateTime?.slice(0, 16) ?? null;
        time.hidden = minute !== null && minute === previousMessageMinute;
        previousMessageMinute = minute;
        // A stream changes one message at a time. Rebuilding every message,
        // with its Markdown, for each chunk kept the main thread busy and
        // delayed typing in long conversations; reuse unchanged messages.
        const key = JSON.stringify([turn.id ?? turns.indexOf(turn), item.id ?? (turn.items || []).indexOf(item)]);
        const signature = JSON.stringify([item, client]);
        const reused = previousMessages.get(key);
        if (reused?.signature === signature) {
          if (reused.node.dataset.openuiKey)
            reused.node.dataset.openuiStreaming = String(!["completed", "failed", "interrupted"].includes(turn.status));
          const previousTime = reused.node.querySelector?.(":scope > .message-footer > .message-time");
          if (previousTime && previousTime.outerHTML !== time.outerHTML) previousTime.replaceWith(time);
          messageNodes.set(key, reused);
          fragment.append(reused.node);
          continue;
        }
        const text = itemText(item);
        const message = node("article", null, "message " + (item.type === "userMessage" ? "user" : "agent"));
        messageNodes.set(key, {signature, node: message});
        message.dataset.searchTurn = turn.id || "search-turn-" + turns.indexOf(turn);
        message.dataset.searchItem = item.id || "search-item-" + (turn.items || []).indexOf(item);
        message.tabIndex = -1;
        const body = node("div", null, item.type === "agentMessage" ? "text markdown" : "text");
        // A response copies as its Markdown source, which pastes faithfully anywhere;
        // a request copies as the words it displays.
        let copyText = text;
        if (item.type === "agentMessage") {
          body.innerHTML = messageMarkdown.render(text);
          globalThis.ResponseActions?.enhance(body);
          if (body.querySelector?.(".openui-block")) {
            message.dataset.openuiKey = JSON.stringify([state.selected, turn.id ?? turns.indexOf(turn), item.id ?? (turn.items || []).indexOf(item)]);
            message.dataset.openuiText = text;
            message.dataset.openuiStreaming = String(!["completed", "failed", "interrupted"].includes(turn.status));
          }
        }
        else {
          const display = globalThis.ThreadMentions?.displayMessage(text) || {text, refs: []};
          body.textContent = display.text;
          copyText = display.text;
          if (display.refs.length) {
            const references = node("div", null, "message-thread-references");
            for (const ref of display.refs) {
              if (ref.kind === "file") {
                const link = node("a", ref.text + " · File");link.href = "#";
                link.onclick = event => {event.preventDefault();openMentionFile(ref).catch(showError);};
                references.append(link);continue;
              }
              const link = node("a", ref.text + " · " + ref.session_id.slice(-8));
              link.href = "/#" + encodeURIComponent(ref.session_id);
              link.setAttribute("aria-label", "Thread reference " + ref.text + " " + ref.session_id);
              link.onclick = event => {
                if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                event.preventDefault(); select(ref.session_id).catch(showError);
              };
              references.append(link);
            }
            body.append(references);
          }
          const images = (item.content || []).filter(c => c.type === "image");
          if (images.length) ChatImageAttachments.appendPreviews(document, body, images);
        }
        message.setAttribute("aria-label", item.type === "userMessage" ? "You" : (state.detail?.work_thread?.client === "muse" ? "Muse Code" : state.detail?.work_thread?.client === "kimi" ? "Kimi" : state.detail?.work_thread?.client === "antigravity" ? "Antigravity" : state.detail?.work_thread?.client === "claude" ? "Claude" : "Codex"));
        message.append(body, messageFooter(time, copyText));
        fragment.append(message);
      } else {
        // Streaming changes one item at a time. Reuse unchanged tool rows,
        // including their disclosure state, instead of churning the full history.
        const key = JSON.stringify([turn.id ?? turns.indexOf(turn), item.id ?? (turn.items || []).indexOf(item)]);
        const signature = toolSignature(item), cached = previousTools.get(key);
        const detail = cached?.signature === signature ? cached.node : node("details", null, "tool");
        toolNodes.set(key, {signature, node: detail});
        detail.dataset.id = item.id; detail.dataset.status = item.status || ""; detail.open = open.has(item.id);
        if (detail !== cached?.node) {
          const text = itemText(item);
          const summary = TurnWork.toolSummary(node, item, text);
          detail.append(summary);
          if (item.statusReason) detail.append(node("p", item.statusReason));
          detail.append(...TurnWork.workBody(node, item, text, markdown => messageMarkdown.render(markdown)));
          const stored = storedOutputControl(item, turn);
          if (stored) detail.append(stored);
          if (item.abridged) detail.append(completeOutputControl(turn));
        }
        if (TurnWork.groupable(item, turn)) {
          let group = workGroups.get(turn);
          if (!group) {
            group = TurnWork.workGroup(node, turn, turn.id || turns.indexOf(turn), TurnWork.counts(turn));
            group.open = open.has(group.dataset.id);
            workGroups.set(turn, group);
            // Anchor at the first work item; prose and coordination cards retain their order.
            fragment.append(group);
          }
          group.append(detail);
        } else fragment.append(detail);
      }
    }
    if (!entry.item && turn.error) fragment.append(node("p", turn.error.message || "This turn failed.", "empty"));
    if (!entry.item && turn.status === "failed") {
      fragment.append(node("p", "Earlier steps may already have completed. Inspect saved progress and verify external actions before repeating them.", "empty"));
      if (turn === turns.at(-1) && !state.detail?.running && state.detail?.work_thread?.browser_session && !state.detail.work_thread.dispatcher) {
        const review = node("button", "Review saved progress", "quiet failure-progress");
        review.disabled = !!state.detailRefreshing || !!state.reviewingFailure?.has(state.selected);
        const threadId = state.selected;
        review.onclick = () => reviewFailedProgress(threadId, turn.id);
        fragment.append(review);
      }
    }
    if (!entry.item && turn.status === "interrupted") fragment.append(node("p",
      turn !== turns.at(-1) || state.detail?.running ? "Earlier turn stopped." : "Turn stopped.", "empty"));
    if (collapseBackground) markBackgroundNodes(fragment, firstNode, turn, turns, describeBackground(turn), backgroundOf);
    if (!entry.item) appendForks(turnIndexes.get(turn));
  }
  // Retain navigation even when the provider cannot return the boundary turn.
  appendForks(null, true);
  if (collapseBackground) foldBackgroundActivity(fragment, backgroundOf, conversation, open);
  if (state.outgoing) {
    state.outgoing.settle(state.selected, state.detail);
    for (const old of el.querySelectorAll("article[data-outgoing]")) old.remove();
    state.outgoing.append(document, fragment, state.selected);
  }
  // A turn may compact before emitting user or agent messages. Keep its live
  // state visible after the historical footer while the transcript catches up.
  const currentTurn = state.detail?.activeTurn ? turns.find(turn => turn.id === state.detail.activeTurn) : turns.at(-1);
  const retry = activeRetry(state.detail);
  if (state.detail?.running && !globalThis.turnElapsedVisible?.(state.detail) &&
      (retry || !(currentTurn?.items || []).some(item => item.type === "agentMessage"))) {
    const working = node("p", retry ? "Provider reconnecting… Saved progress is retained." : "Working…", "empty");
    working.setAttribute("role", "status");
    fragment.append(working);
  }
  if (globalThis.OpenUIThread) {
    const thread = state.selected;
    OpenUIThread.commit(el, fragment, {
      thread,
      theme: document.documentElement?.dataset.theme || "light",
      disabled: !state.detail?.work_thread?.browser_session || state.detail.work_thread.attention === "archived" || state.closing?.has(thread),
      onAction: text => sendOpenUIResponse(thread, text),
    });
  } else if (globalThis.ResponseActions) ResponseActions.commit(el, fragment);
  else el.replaceChildren(fragment);
  conversation.toolNodes = toolNodes;
  conversation.messageNodes = messageNodes;
  const disclosureThread = state.selected;
  for (const detail of el.querySelectorAll("details[data-id]")) {
    if (!disclosureListeners.has(detail)) {
      detail.addEventListener("toggle", () => {
        rememberDisclosure(detail, open, disclosureThread);
        if (detail.open) detail.onDisclosureOpen?.();
      });
      disclosureListeners.add(detail);
    }
  }
  const subagent = state.detail?.work_thread?.native_subagent;
  if (subagent) el.append(node("p", state.detail?.thread.historyError || (subagent.state === "working"
    ? "This subagent is working for " + subagentParent(state.detail.work_thread).title + ". Only that conversation can message it."
    : "This subagent has finished. Its transcript is read-only."), "empty"));
  else if (state.detail?.work_thread?.browser_session === false) el.append(node("p", state.detail?.thread.historyError ||
    "Read-only conversation. Continue in its original app or terminal session, or use Continue in browser when available.", "empty"));
  else if (!el.childNodes.length) {
    el.append(node("span", "This is the beginning of your session.", "sr-only"),
      node("p", "What would you like to work on?", "conversation-prompt"));
  }
  state.asks?.thread.setTimeline(el, state.selected, askMarkerFocus);
  state.responseActions?.update();
  if (state.timelineScroll) state.timelineScroll.afterRender(atBottom);
  else if (atBottom) el.scrollTop = el.scrollHeight;
  if (state.messageTarget && state.messageTarget.thread === state.selected) focusAgentMessage(state.messageTarget.id);
  if (state.searchTarget?.thread === state.selected) focusSearchMessage(state.searchTarget);
}
async function sendOpenUIResponse(thread, text) {
  const detail = state.detail;
  if (thread !== state.selected || !detail?.work_thread?.browser_session || detail.work_thread.attention === "archived" || state.closing?.has(thread)) {
    throw new Error("Reopen this thread to send a response.");
  }
  const dispatcher = !!detail.work_thread.dispatcher;
  const body = {message: text};
  if (state.sourceWindowId) body.windowId = state.sourceWindowId;
  if (dispatcher) {
    body.askDispatcher = true;
    body.requestId = DispatchUI.requestKey(sessionStorage, thread, body);
  }
  await api(sessionPath(thread) + (!dispatcher && detail.running ? "/queue" : "/messages"), body);
  // A refresh failure must not invite resending an already accepted response.
  try { if (thread === state.selected) await refreshDetail(); await refreshList(); }
  catch (error) { console.warn("OpenUI response accepted before refresh failed", error); }
}
function focusSearchMessage(target) {
  if (target.thread !== state.selected) return false;
  state.searchTarget = target;
  const messages = [...$("timeline").querySelectorAll("[data-search-item]")];
  // Links saved from earlier searches name only a turn position ("turn-12").
  const wholeTurn = /^turn-\d+$/.test(target.item);
  const found = messages.find(el => el.dataset.searchTurn === target.turn && el.dataset.searchItem === target.item) ||
    (wholeTurn && messages.find(el => el.dataset.searchTurn === target.turn));
  if (!found) return false;
  for (const el of messages) el.classList.toggle("search-target", el === found);
  found.scrollIntoView({block: "center"}); found.focus({preventScroll: true});
  state.timelineScroll?.restore($("timeline").scrollTop);
  state.searchTarget = null;
  return true;
}
// A search result can point before the latest turns. Its target makes the
// read complete; a read already in flight may still hold only the recent view.
async function openSearchTarget(route) {
  const target = route.item && {thread: route.id, turn: route.turn, item: route.item};
  if (target) state.searchTarget = target;
  await select(route.id);
  if (!target || state.selected !== route.id || focusSearchMessage(target)) return;
  if (state.detail?.thread?.view === "recent") {
    await conversationEntry(route.id).pending?.catch(() => {});
    state.searchTarget = target;
    await refreshDetail();
  }
  if (state.selected === route.id && !focusSearchMessage(target))
    throw new Error("The matching message is no longer available in this conversation's saved history.");
}
function focusAgentMessage(id) {
  if (!/^\d+$/.test(String(id))) return;
  state.messageTarget = {thread: state.selected, id};
  const card = document.getElementById("agent-message-" + id);
  if (!card) return;
  card.scrollIntoView({block: "center"});
  card.focus({preventScroll: true});
  state.timelineScroll?.restore($("timeline").scrollTop);
  state.messageTarget = null;
}
async function openAgentMessage(thread, id) {
  try {
    if (state.paneMode) { await window.parent.agentCoordOpenMessage(thread, id); return; }
    if (window.agentCoordPanes?.active) { await window.agentCoordPanes.openThread(thread, {messageId: id}); return; }
    state.messageTarget = {thread, id};
    await select(thread);
    if (state.selected === thread) {
      if (!document.getElementById("agent-message-" + id) && state.detail?.coordinationMessagesWindowed) {
        await refreshAgentMessages();
      }
      if (state.selected === thread) focusAgentMessage(id);
    }
  } catch (error) { showError(error); }
}
async function refreshAgentMessages() {
  const id = state.selected;
  if (!id || !state.detail || isSessionDraft()) return;
  const entry = conversationEntry(id), request = entry.messageRequest = (entry.messageRequest || 0) + 1;
  const result = await api(threadPath(id) + "/messages");
  if (state.selected !== id || state.conversations.get(id) !== entry || request !== entry.messageRequest) return;
  const bodies = entry.fullMessageBodies ||= new Map();
  for (const item of result.data || []) if (item && typeof item.body === "string") bodies.set(item.id, item.body);
  state.detail.coordinationMessagesWindowed = false;
  if (JSON.stringify(state.detail.coordinationMessages) === JSON.stringify(result.data)) return;
  state.detail.coordinationMessages = result.data;
  entry.detail = state.detail; entry.nodes = null;
  renderTimeline();
  state.dispatchDock?.update(state.detail);
}
function requestButton(label, decision, request, form) {
  const id = state.selected;
  const button = node("button", label, decision === "accept" ? "primary" : "quiet"); button.type = "button";
  button.onclick = () => action(async () => {
    const ticket = state.rollUp?.ticket(id);
    const body = {decision};
    if (form) Object.assign(body, form());
    await api(sessionPath(id) + "/requests/" + encodeURIComponent(request.key), body);
    if (id === state.selected) await refreshDetail();
    await refreshList();
    await state.rollUp?.responded(ticket, {pending: !!state.detail?.requests?.length});
  }, button);
  return button;
}
function approvalCommand(command) {
  // Avoid creating a large DOM for scripts. Preserve all whitespace for copying.
  if (typeof command !== "string") return node("pre", JSON.stringify(command, null, 2));
  if (command.length > 4096) return node("pre", command);
  const parts = command.split(/(\s+)/);
  if (parts.length > 255) return node("pre", command);
  const operation = node("pre");
  for (const part of parts) {
    if (!part) continue;
    if (!/\S/.test(part)) {
      operation.append(part);
      continue;
    }
    // If a path outgrows the line, keep its filename together when possible.
    const start = part.lastIndexOf("/") + 1;
    const argument = node("span", part.slice(0, start || part.length));
    if (start && start < part.length) argument.append(node("span", part.slice(start)));
    operation.append(argument);
  }
  return operation;
}

function approvalDetails(label, value, permissions = false) {
  const raw = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  const operation = node("pre", raw);
  // Render the final empty line so browser selection includes its newline.
  if (raw.endsWith("\n")) operation.append(node("br"));
  if (raw.length > 16384) return operation;
  let fields = value;
  if (typeof value === "string") {
    try {
      fields = JSON.parse(value);
      // Parsing can round numbers or discard duplicate keys. Ignore only
      // whitespace outside quoted strings when checking the round trip.
      const compact = value.replace(/"(?:[^"\\]|\\.)*"|\s+/g, token => token.startsWith('"') ? token : "");
      if (JSON.stringify(fields) !== compact) return operation;
    } catch { return operation; }
  }
  // Only fold the serialization when every field has a readable counterpart.
  const rows = node("dl");
  function add(name, item) {
    rows.append(node("dt", name), node("dd", item));
  }
  if (!fields || typeof fields !== "object" || Array.isArray(fields)) return operation;
  for (const [key, item] of Object.entries(fields)) {
    if (permissions && key === "fileSystem" && item && typeof item === "object" && Object.keys(item).length) {
      for (const [mode, paths] of Object.entries(item)) {
        if (!["read", "write"].includes(mode) || !Array.isArray(paths) || !paths.length) return operation;
        for (const path of paths) {
          if (typeof path !== "string" || !path.trim()) return operation;
          add(mode === "read" ? "Read" : "Write", path);
        }
      }
    } else if (permissions && key === "network" && typeof item?.enabled === "boolean" && Object.keys(item).length === 1) {
      add("Network", item.enabled ? "Enabled" : "Disabled");
    } else {
      if (!key.trim() || (typeof item !== "string" && typeof item !== "number" && typeof item !== "boolean")) return operation;
      if (typeof item === "string" && (!item.trim() || item.includes("\n"))) return operation;
      add(key === "file_path" ? "File path" : key, String(item));
    }
  }
  if (!rows.childElementCount) return operation;
  const details = node("details");
  details.append(node("summary", label), operation);
  const review = node("div");
  review.append(rows, details);
  return review;
}

function renderApproval(request, box, actions, position) {
  const {params, method} = request;
  const client = state.detail?.work_thread?.client || "codex";
  const provider = {muse: "Muse Code", kimi: "Kimi", antigravity: "Antigravity", claude: "Claude", codex: "Codex"}[client] || client;
  const permissions = method === "item/permissions/requestApproval";
  const files = method === "item/fileChange/requestApproval";
  // These adapters share the command approval method for arbitrary tool inputs.
  const tool = ["claude", "kimi", "antigravity", "muse"].includes(client);
  const hasInput = params.command != null && params.command !== "";
  const purpose = permissions ? "use these permissions" : files ? "change files" :
    params.networkApprovalContext ? "access the network" : tool ? "use this tool" :
    hasInput ? "run this command" : "proceed";
  const title = "Allow " + provider + " to " + purpose + "?";
  const heading = node("h3", title);
  const logo = globalThis.providerLogo?.(client);
  if (logo) heading.prepend(logo);
  box.classList.add("approval");
  box.setAttribute("aria-label", title);
  const review = node("div", null, "approval-review");
  review.tabIndex = 0;
  review.append(heading);
  if (params.reason) review.append(node("p", params.reason));
  if (hasInput) review.append(tool ? approvalDetails("Tool input", params.command) : approvalCommand(params.command));
  if (params.grantRoot) review.append(node("pre", params.grantRoot));
  if (params.permissions) review.append(approvalDetails("Permission details", params.permissions, true));
  if (params.networkApprovalContext) review.append(approvalDetails("Network details", params.networkApprovalContext));
  if (!hasInput && !params.grantRoot && !params.permissions && !params.networkApprovalContext) {
    review.append(files ? node("pre", "Apply the file changes shown above.") : node("p", "No operation details provided."));
  }
  box.append(review);
  const choices = params.availableDecisions || (permissions ? ["accept", "decline"] : ["accept", "acceptForSession", "decline", "cancel"]);
  const labels = {accept: permissions && client === "codex" ? "Allow for this turn" : "Allow once",
    acceptForSession: "Allow for this session", decline: "Decline", cancel: "Cancel"};
  let consequence;
  if (client === "claude" && choices.includes("decline") && choices.includes("cancel")) {
    consequence = node("span", "Cancel also interrupts Claude.", "approval-consequence");
    consequence.id = "approval-consequence-" + position;
  }
  for (const decision of choices) {
    if (typeof decision !== "string" || !Object.hasOwn(labels, decision)) continue;
    const button = requestButton(labels[decision], decision, request);
    if (decision === "accept" || decision === "acceptForSession") button.classList.add("grant");
    if (consequence && (decision === "decline" || decision === "cancel")) {
      button.setAttribute("aria-describedby", consequence.id);
    }
    actions.append(button);
  }
  if (consequence) actions.append(consequence);
}
function renderRequests() {
  const area = $("requests");
  if (state.detailRefreshing || state.conversations?.get(state.selected)?.requestsRefreshing) { area.replaceChildren(); delete area.dataset.signature; return; }
  // Preserve partially entered answers while unrelated events stream.
  const requests = state.detail?.requests || [];
  const signature = JSON.stringify(requests.map(r => [r.key, r.method]));
  // Keep question definitions off DOM attributes. A provider may reuse a key
  // for a different question, or another session may have the same keys.
  const definitions = new Map();
  for (const request of requests) {
    if (request.method === "item/tool/requestUserInput" || request.method === "mcpServer/elicitation/request") {
      definitions.set(request, JSON.stringify([state.selected, request.key, request.method, request.params]));
    }
  }
  const drafts = new Map();
  for (const section of area.childNodes) {
    if (section.questionDefinition) drafts.set(section.questionDefinition, section);
  }
  if (area.dataset.signature === signature && [...definitions.values()].every(key => drafts.has(key))) return;
  const focused = area.ownerDocument?.activeElement;
  area.dataset.signature = signature; area.replaceChildren();
  for (const request of requests) {
    const definition = definitions.get(request);
    const draft = drafts.get(definition);
    if (draft) {
      area.append(draft);
      if (draft.contains(focused)) focused.focus();
      continue;
    }
    const box = node("section", null, "request");
    const actions = node("div", null, "actions");
    if (definition) box.questionDefinition = definition;
    if (request.method === "item/tool/requestUserInput") {
      renderProviderQuestions(request, box, actions);
    } else if (request.method === "mcpServer/elicitation/request") {
      renderToolInput(request, box, actions);
    } else if (["item/commandExecution/requestApproval", "item/fileChange/requestApproval", "item/permissions/requestApproval"].includes(request.method)) {
      renderApproval(request, box, actions, area.childElementCount);
    } else {
      box.append(node("h3", "This request is not supported yet"), node("p", "Cancel this request to continue."));
      actions.append(requestButton("Cancel request", "cancel", request));
    }
    box.append(actions); area.append(box);
  }
}

// A refresh may remove and recreate the controls before the response arrives.
// Track only unresolved endpoints and their most recently mounted buttons.
const pendingToolDecisions = new Map();

let toolDescriptionSequence = 0;

function renderToolInput(request, box, actions) {
  const params = request.params;
  const signIn = params.mode === "url";
  box.classList.add("tool-input");
  const body = node("div", null, "tool-fields");
  const heading = node("div", null, "tool-heading");
  heading.append(node("h3", params.message || (signIn ? "Sign in" : "Tool input")));
  if (signIn && params.serverName) {
    const attribution = node("span", "Requested by ", "tool-attribution");
    attribution.append(node("bdi", params.serverName));
    heading.append(attribution);
  }
  body.append(heading);
  box.append(body);

  const fields = [];
  if (signIn) {
    box.classList.add("tool-sign-in");
    let url;
    try { url = new URL(params.url); } catch { /* Keep malformed destinations inert. */ }
    if (url && ["http:", "https:"].includes(url.protocol)) {
      const label = "Sign in at " + url.host;
      const link = node("a", label, "primary");
      link.setAttribute("aria-label", label + " (opens in a new tab or window)");
      const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      icon.setAttribute("viewBox", "0 0 24 24");
      icon.setAttribute("aria-hidden", "true");
      const path = document.createElementNS(icon.namespaceURI, "path");
      path.setAttribute("d", "M14 3h7v7M21 3 10 14M10 5H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-5");
      icon.append(path);
      link.append(icon);
      link.href = url.href;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      body.append(link, node("span", "After signing in, return here and choose Continue."));
    } else {
      body.append(node("span", "No valid sign-in link was provided."));
    }
  } else {
    for (const [key, schema] of Object.entries(params.requestedSchema?.properties || {})) {
      const label = node("label");
      const caption = node("span", schema.title || key);
      const input = node(schema.enum ? "select" : "input");
      const numeric = ["number", "integer"].includes(schema.type);
      if (schema.enum) {
        for (const value of schema.enum) {
          const option = node("option", String(value));
          option.value = String(value);
          input.append(option);
        }
      } else {
        input.type = schema.type === "boolean" ? "checkbox" : numeric ? "number" : "text";
        if (schema.type === "number") input.step = "any";
      }
      if (input.type === "checkbox") label.append(input, caption);
      else label.append(caption, input);
      body.append(label);
      fields.push([key, () => {
        if (schema.enum) return schema.enum[input.selectedIndex];
        if (input.type === "checkbox") return input.checked;
        return numeric ? Number(input.value) : input.value;
      }]);
    }
  }

  const accept = requestButton("Continue", "accept", request, () => ({
    content: Object.fromEntries(fields.map(([key, read]) => [key, read()]))
  }));
  if (signIn) accept.className = "tool-continue";
  const cancel = requestButton("Cancel", "cancel", request);
  const endpoint = JSON.stringify([state.selected, request.key]);
  const buttons = [accept, cancel];
  function lockDecisions() {
    pendingToolDecisions.set(endpoint, buttons);
    for (const button of buttons) button.disabled = true;
  }
  if (pendingToolDecisions.has(endpoint)) lockDecisions();
  for (const button of buttons) {
    const submit = button.onclick;
    button.onclick = async () => {
      if (pendingToolDecisions.has(endpoint)) return;
      lockDecisions();
      try { await submit(); }
      finally {
        for (const current of pendingToolDecisions.get(endpoint)) current.disabled = false;
        pendingToolDecisions.delete(endpoint);
      }
    };
  }
  actions.append(accept, cancel);
  if (!signIn) {
    box.classList.add("tool-form");
    const effect = fields.length ? "Continue sends your input" : "Continue sends your acceptance";
    const description = node("span", effect, "tool-effect");
    if (params.serverName) description.append(" to ", node("bdi", params.serverName));
    description.append(".");
    description.id = "tool-effect-" + ++toolDescriptionSequence;
    accept.setAttribute("aria-describedby", description.id);
    actions.append(description);
  }
}

function renderProviderQuestions(request, box, actions) {
  const {questions = [], allowCancel} = request.params;
  const client = state.detail?.work_thread?.client;
  const provider = ({muse: "Muse Code", kimi: "Kimi", antigravity: "Antigravity", claude: "Claude"})[client] || "Codex";
  box.classList.add("provider-questions");
  const body = node("div", null, "question-fields");
  box.append(body);
  const requiredLabels = [];
  const fields = questions.map((question, index) => {
    const group = node("fieldset");
    const legend = node("legend", question.question);
    const options = question.options || [];
    const fixed = question.allowCustomAnswer === false;
    const suggestionsAllowed = options.length && !fixed && !question.multiSelect && !question.isSecret;
    if (suggestionsAllowed) legend.append(node("span", "Choose or type your answer", "question-guidance"));
    if (questions.length > 1) {
      const required = node("span", "Required", "question-required");
      requiredLabels.push(required);
      legend.append(required);
    }
    group.append(legend);
    body.append(group);
    const choices = node("div", null, "question-choices");
    const multipleWithText = !fixed && question.multiSelect && !question.isSecret;
    if (options.length && (fixed || multipleWithText)) {
      const controls = options.map(option => {
        const label = node("label");
        const input = node("input");
        input.type = question.multiSelect ? "checkbox" : "radio";
        input.name = JSON.stringify([request.key, index]);
        input.value = option.value || option.label;
        input.disabled = !input.value.trim();
        const caption = node("span", option.label);
        if (multipleWithText && option.description) {
          input.setAttribute("aria-label", option.label);
          input.setAttribute("aria-description", option.description);
          caption.append(node("span", option.description));
        }
        // Native focus scrolling only reveals the small checkbox or radio.
        input.onfocus = () => {
          label.scrollIntoView({block: "nearest"});
          if (label.offsetHeight > body.clientHeight) input.scrollIntoView({block: "center"});
        };
        label.append(input, caption);
        choices.append(label);
        return input;
      });
      group.append(choices);
      let custom;
      if (multipleWithText) {
        const label = node("label", "Custom answer (optional)", "question-custom");
        custom = node("input", null, "question-answer");
        custom.type = "text";
        custom.setAttribute("aria-label", question.question + " Custom answer (optional)");
        label.append(custom);
        group.append(label);
      }
      return () => {
        const values = new Set(controls.filter(input => input.checked).map(input => input.value));
        if (custom?.value.trim()) values.add(custom.value);
        return [...values];
      };
    }
    const input = node("input", null, "question-answer");
    input.type = question.isSecret ? "password" : "text";
    input.required = true;
    input.setAttribute("aria-label", question.question);
    input.placeholder = "Type your answer";
    if (suggestionsAllowed) {
      const suggestions = options.map(option => {
        const button = node("button", option.label);
        button.type = "button";
        if (option.description) button.append(node("span", option.description));
        button.onclick = () => {
          input.value = option.label;
          reflectSuggestion();
          updateDraft();
          input.focus();
        };
        choices.append(button);
        return button;
      });
      const response = node("div", null, "question-suggestions");
      input.setAttribute("aria-label", "Your answer · " + question.question);
      response.append(choices, input);
      group.append(response);
      function reflectSuggestion() {
        suggestions.forEach((button, i) =>
          button.setAttribute("aria-pressed", String(input.value === options[i].label)));
      }
      input.oninput = reflectSuggestion;
      reflectSuggestion();
    } else group.append(input);
    return () => input.value.trim() ? [input.value] : [];
  });

  const status = node("span");
  status.setAttribute("role", "status");
  const send = requestButton(fields.length > 1 ? "Send answers" : "Send answer", "accept", request,
    () => ({answers: Object.fromEntries(fields.map((read, i) => [questions[i].id, {answers: read()}]))}));
  const cancel = allowCancel && requestButton("Cancel", "cancel", request);
  actions.append(status);
  if (cancel) actions.append(cancel);
  actions.append(send);

  let pending = false;
  function updateDraft() {
    const responses = fields.map(read => read());
    requiredLabels.forEach((label, index) => {
      const answered = String(responses[index].length > 0);
      if (label.getAttribute("aria-hidden") !== answered) label.setAttribute("aria-hidden", answered);
    });
    const count = responses.filter(values => values.length).length;
    send.disabled = pending || !count || count !== fields.length;
    const progress = fields.length > 1 ? count + " of " + fields.length + " answered"
      : questions[0]?.multiSelect ? responses[0].length + " selected" : "";
    const summary = progress ? provider + " · " + progress : provider;
    if (status.textContent !== summary) status.textContent = summary;
  }
  body.oninput = updateDraft;
  updateDraft();
  for (const button of [send, cancel].filter(Boolean)) {
    const submit = button.onclick;
    button.onclick = async () => {
      if (pending || button.disabled) return;
      pending = true;
      body.inert = true;
      if (cancel) cancel.disabled = true;
      updateDraft();
      try { await submit(); }
      finally {
        pending = false;
        body.inert = false;
        if (cancel) cancel.disabled = false;
        updateDraft();
      }
    };
  }
}
function scheduleTimelineRender({userMessage = false} = {}) {
  const pending = state.timelineRender;
  if (pending?.id === state.selected && pending.detail === state.detail && (!userMessage || pending.userMessage)) return;
  if (pending) clearTimeout(pending.timer);
  const render = {id: state.selected, detail: state.detail, userMessage};
  state.timelineRender = render;
  const paint = () => {
    if (state.timelineRender !== render) return;
    state.timelineRender = null;
    if (state.selected !== render.id || state.detail !== render.detail) return;
    renderTimeline(); renderStatus();
  };
  // All user input in this event batch paints together immediately. Streamed
  // output still uses the bounded timer, including in hidden panes.
  if (userMessage) Promise.resolve().then(paint);
  else render.timer = setTimeout(paint, 50);
}
let listPaintFrame;
function requestListPaint() {
  if (listPaintFrame !== undefined || document.hidden) return;
  listPaintFrame = requestAnimationFrame(() => {
    listPaintFrame = undefined;
    renderList();
  });
}
function applyEvent(event) {
  if (event.method === "browser/notificationPreferences") {
    state.config.notificationPreferences = event.params;
    state.listSignature = "";
    renderList();
    return;
  }
  if (event.method === "browser/schedules") { state.schedules?.refresh().catch(showError); return; }
  if (event.method === "coordination/messageSent") { state.agentTreeController?.message(event.params); return; }
  if (event.method === "thread/closedWhenDone") { threadClosedWhenDone(event.params.threadId).catch(showError); return; }
  const cached = state.conversations?.get(event.params.threadId);
  if (event.turnActivity) {
    const id = event.params.threadId, next = event.turnActivity;
    const current = state.detail?.work_thread?.thread_id === id ? state.detail : null;
    const targets = new Set([current?.work_thread, cached?.detail?.work_thread,
      state.sessions.find(thread => thread.thread_id === id), state.viewThreads?.find(thread => thread.thread_id === id)]);
    for (const thread of targets) {
      if (thread && (thread.turn_health?.turn_id === next.turn_id || thread.turn_id === next.turn_id ||
          thread === current?.work_thread && current.activeTurn === next.turn_id) &&
          (thread.turn_health?.provider_output_at ?? 0) <= next.provider_output_at) {
        const previous = globalThis.TurnWork?.activity(thread, next.turn_id);
        thread.turn_health = {...thread.turn_health, ...next};
        if (previous && previous !== globalThis.TurnWork?.activity(thread, next.turn_id)) requestListPaint();
      }
    }
    if (current) renderTurnElapsed();
  }
  if (event.method === "browser/messageAccepted") {
    const id = event.params.threadId;
    // Unopened conversations restore receipts on their next read. An evicted
    // conversation still needs acceptance while its outgoing send is unresolved.
    if (!cached && state.selected !== id && !state.outgoing?.list(id).length) return;
    const detail = cached?.detail || (state.selected === id ? state.detail : null);
    if (state.outgoing?.confirm(id, [event.params])) {
      if (cached) cached.revision++;
      if (state.selected === id && state.timelineThread === id)
        state.outgoing.update(document, $("timeline"), id, detail);
    }
    return;
  }
  if (event.method === "turn/wait/updated") {
    const fields = {turn_wait_turn_id: event.params.turnId, turn_wait_seconds: event.params.turnWaitSeconds,
      turn_waiting_since: event.params.turnWaitingSince};
    if (cached) cached.streamedWait = fields;
    // Apply only to the turn each copy displays; a replayed or late event for
    // another turn must not replace its accounting.
    const displayedTurn = detail => detail?.activeTurn || detail?.thread?.turns?.at(-1)?.id || detail?.work_thread?.turn_id;
    const current = state.detail?.work_thread?.thread_id === event.params.threadId ? state.detail : null;
    for (const detail of new Set([cached?.detail, current])) {
      if (detail?.work_thread && displayedTurn(detail) === event.params.turnId)
        detail.work_thread.execution = {...detail.work_thread.execution, ...fields};
    }
    if (current) renderTurnElapsed();
    return;
  }
  if (event.method === "thread/usage/updated") {
    if (cached) cached.streamedUsage = true;
    if (cached?.detail?.work_thread) cached.detail.work_thread.usage = event.params.usage;
    if (state.detail?.work_thread?.thread_id === event.params.threadId) {
      state.detail.work_thread.usage = event.params.usage;
      renderStatus();
    }
    return;
  }
  const streamedItem = state.detail && event.params.threadId === state.selected && !event.requestKey &&
    event.method.startsWith("item/") && event.params.turnId && (event.params.item?.id || event.params.itemId);
  if (cached) {
    if (streamedItem && cached.streamedItems) {
      const ids = cached.streamedItems.get(event.params.turnId) || new Set();
      ids.add(event.params.item?.id || event.params.itemId);
      cached.streamedItems.set(event.params.turnId, ids);
    } else if (!streamedItem) cached.revision++;
  }
  if (event.method === "browser/changed" && event.params.projectCwd) {
    for (const list of [state.sessions, state.viewThreads]) for (const thread of list || []) {
      if (thread.thread_id === event.params.threadId) Object.assign(thread, {project_cwd: event.params.projectCwd, cwd: event.params.projectCwd});
    }
    if (cached?.detail?.work_thread) Object.assign(cached.detail.work_thread, {project_cwd: event.params.projectCwd, cwd: event.params.projectCwd});
    if (state.selected === event.params.threadId && !state.paneMode && state.threadMoveSubmitting !== event.params.threadId) {
      select(event.params.threadId).catch(showError);
      return;
    }
  }
  if (!state.detail || event.params.threadId !== state.selected) return;
  const {method, params} = event;
  if (method === "coordination/messages") {
    // Every delivery to or from a coordinating agent signals here. A windowed
    // conversation revalidates its open view (304 when unchanged) instead of
    // reading and redrawing the complete message history for each signal.
    if (state.config?.compositeOpen && state.detail.coordinationMessagesWindowed) scheduleDetail();
    else if (document.hidden) state.backgroundDetailPending = true;
    else refreshAgentMessages().catch(showError);
    return;
  }
  if (event.requestKey) { state.detail.requests.push({key: event.requestKey, method, params}); renderRequests(); renderStatus(); if (state.detailRefreshing) scheduleDetail(); return; }
  if (method === "turn/started") {
    state.detail.running = true; state.detail.activeTurn = params.turn.id;
    const turns = state.detail.thread.turns ||= [];
    const turn = turns.find(t => t.id === params.turn.id);
    if (turn) Object.assign(turn, {...params.turn, items: turn.items});
    else turns.push({...params.turn, items: params.turn.items || []});
    renderTimeline();
  }
  if (method === "turn/completed") {
    if (state.detail.activeTurn && state.detail.activeTurn !== params.turn?.id) return;
    state.detail.running = false; state.detail.activeTurn = null;
    const turns = state.detail.thread.turns ||= [];
    const turn = turns.find(t => t.id === params.turn?.id);
    if (turn) Object.assign(turn, {...params.turn, items: params.turn.items?.length ? params.turn.items : turn.items});
    else if (params.turn?.id) turns.push({...params.turn, items: params.turn.items || []});
    trimHiddenConversation(state.detail, cached);
    renderTimeline(); scheduleDetail();
  }
  if (method === "turn/retry") {
    const turn = state.detail.thread.turns?.find(turn => turn.id === params.turnId);
    if (!turn || !state.detail.running || state.detail.activeTurn !== params.turnId || turn.status !== "inProgress") return;
    Object.assign(turn, params.turn);
    renderTimeline();
  }
  if (method === "serverRequest/resolved" || method === "browser/requests") scheduleDetail();
  if (method === "browser/changed") scheduleDetail();
  if (!method.startsWith("item/") || !params.turnId) { renderStatus(); return; }
  const turns = state.detail.thread.turns ||= [];
  let turn = turns.find(t => t.id === params.turnId);
  if (!turn) { turn = {id: params.turnId, items: [], status: "inProgress", startedAt: params.turnStartedAt}; turns.push(turn); }
  if (Object.hasOwn(params, "retryDiagnostic")) turn.retryDiagnostic = params.retryDiagnostic;
  if (Number.isInteger(params.backgroundCommandCount)) turn.backgroundCommandCount = params.backgroundCommandCount;
  if (turn.startedAt == null && params.turnStartedAt != null) turn.startedAt = params.turnStartedAt;
  if (params.item) {
    const index = turn.items.findIndex(i => i.id === params.item.id);
    if (index < 0) turn.items.push(params.item); else turn.items[index] = params.item;
  } else if (params.itemId && typeof params.delta === "string") {
    let item = turn.items.find(i => i.id === params.itemId);
    if (!item && method === "item/agentMessage/delta") { item = {id: params.itemId, type: "agentMessage", text: ""}; turn.items.push(item); }
    if (item && method === "item/agentMessage/delta") item.text = (item.text || "") + params.delta;
    if (item && method === "item/commandExecution/outputDelta") appendCommandOutput(item, params.delta);
  }
  scheduleTimelineRender({userMessage: params.item?.type === "userMessage"});
}
// A hidden window does not read the conversation again, so every turn streamed
// while the Mac is unattended would stay in memory until the window is shown.
// Keep the displayed window. Showing the window reads the server's view, and
// the earlier-turns control continues from the first kept turn meanwhile.
function trimHiddenConversation(detail, entry) {
  if (!document.hidden || entry?.allTurns || entry?.completeHistory) return;
  const turns = detail?.thread?.turns;
  const excess = Array.isArray(turns) ? turns.length - TIMELINE_WINDOW_TURNS : 0;
  if (excess <= 0) return;
  const removed = turns.splice(0, excess);
  for (const turn of removed) { entry?.hydratedTurns?.delete(turn.id); entry?.loadingTurns?.delete(turn.id); }
  detail.thread.earlierTurns = (detail.thread.earlierTurns || 0) + excess;
  detail.thread.beforeSeq = (Number.isInteger(detail.thread.beforeSeq) ? detail.thread.beforeSeq : 0) + excess;
}
let listTimer, detailTimer;
let listTimerDue = 0;
let listScheduledAt = 0;
// With many agents working, inventory events arrive several times a second.
// Each refresh rereads and parses the whole thread list, so read it at most
// once per interval; a pending refresh is kept rather than postponed by the
// next event, which could otherwise defer it indefinitely.
const LIST_REFRESH_INTERVAL = 2000;
const INACTIVE_REFRESH_INTERVAL = 15000;
function backgroundRefreshAllowed(kind, {ssePush = false} = {}) {
  if (document.hidden) return false;
  if (ssePush) return true;
  const now = Date.now(), previous = state.backgroundReads?.[kind];
  if (!document.hasFocus() && previous !== undefined && now - previous < INACTIVE_REFRESH_INTERVAL) return false;
  (state.backgroundReads ||= {})[kind] = now;
  return true;
}
function reportBackgroundRefreshError(error, hasLoadedState) {
  if (!hasLoadedState) showError(error);
}
function refreshBackgroundView({reconcile = false} = {}) {
  // A pending reconciliation waits for the page to be visible: a hidden page's
  // reads are suspended with it and would fail when it returns.
  if (document.hidden) return;
  if (!state.paneMode && ((reconcile && state.backgroundListPending) || backgroundRefreshAllowed("list", {ssePush: reconcile}))) {
    state.backgroundListPending = false;
    refreshList({background: true}).catch(error => reportBackgroundRefreshError(error, Boolean(state.inventoryOpen)));
  }
  if ((reconcile && state.backgroundDetailPending) || backgroundRefreshAllowed("detail", {ssePush: reconcile})) {
    const hasDetail = () => Boolean(state.detail || (state.selected && state.conversations?.get(state.selected)?.detail));
    if (reconcile || state.backgroundDetailPending) {
      state.backgroundDetailPending = false;
      refreshDetail({background: true}).catch(error => reportBackgroundRefreshError(error, hasDetail()));
    } else refreshThread({background: true}).catch(error => reportBackgroundRefreshError(error, hasDetail()));
    window.agentCoordPanes?.refresh();
  }
}
// A visible but unfocused window stays current while nobody works in it. With
// many agents active the inventory changes continuously, and each read
// transfers and redraws the whole thread list (about 1 MB for 200 threads), so
// routine changes read at most every 15 seconds there. Completions, approvals,
// snoozes and requests still read at once, and focusing the window reads now.
function scheduleList({attention = false} = {}) {
  const now = Date.now();
  const interval = attention || document.hasFocus() ? LIST_REFRESH_INTERVAL : INACTIVE_REFRESH_INTERVAL;
  const wait = Math.max(150, interval - (now - listScheduledAt));
  if (listTimer) {
    if (now + wait >= listTimerDue) return;
    clearTimeout(listTimer);
  }
  listTimerDue = now + wait;
  listTimer = setTimeout(() => {
    listTimer = null; listScheduledAt = Date.now();
    if (backgroundRefreshAllowed("list", {ssePush: Boolean(globalThis.agentCoordEventsConnected)})) {
      state.backgroundListPending = false;
      refreshList({background: true}).catch(error => reportBackgroundRefreshError(error, Boolean(state.inventoryOpen)));
    } else state.backgroundListPending = true;
  }, wait);
}
function scheduleDetail() {
  clearTimeout(detailTimer);
  detailTimer = setTimeout(() => {
    if (backgroundRefreshAllowed("detail", {ssePush: Boolean(globalThis.agentCoordEventsConnected)})) {
      state.backgroundDetailPending = false;
      const hasDetail = () => Boolean(state.detail || (state.selected && state.conversations?.get(state.selected)?.detail));
      refreshDetail({background: true}).catch(error => reportBackgroundRefreshError(error, hasDetail()));
    } else state.backgroundDetailPending = true;
  }, 100);
}
function connect() {
  state.disconnectEvents?.();
  let retryTimer;
  const events = state.eventStream = new EventSource(base + "events?after=" + (state.config.eventCursor ?? 0)
    + "&completion_after=" + state.config.completionCursor + "&images=references");
  if (state.updateSubmissions) {
    // Broadcast only invalidation to this window and its same-origin panes.
    // Receipt contents are read using the selected conversation's own route.
    const changed = event => {
      if (state.eventStream !== events) return;
      let watchKeys;
      if (event.data) {
        try { watchKeys = JSON.parse(event.data).watchKeys; }
        catch { /* Unknown signals refresh the selected conversation. */ }
      }
      window.dispatchEvent(new CustomEvent("agent-coord-update-submissions", {detail: watchKeys}));
    };
    events.addEventListener("update-submission-change", changed);
    events.addEventListener("open", changed);
  }
  events.onopen = () => {
    if (state.eventStream !== events) return;
    globalThis.agentCoordEventsConnected = true;
    state.transport?.received();
    resetConversationRecovery();
    for (const entry of state.conversations?.values() || []) entry.revision++;
    $("connection").replaceChildren(node("span", "Connected locally", "sr-only"));
    $("connection").title = "Connected locally";
    $("connection").dataset.state = "connected";
    scheduleList({attention: true}); // Events missed while disconnected.
    if (state.selected) scheduleDetail();
  };
  const interrupted = events.onerror = () => {
    if (state.eventStream !== events) return;
    globalThis.agentCoordEventsConnected = false;
    state.transport?.failed();
    $("connection").textContent = state.transport?.status() === "offline" ? "Network offline" : "Reconnecting…";
    $("connection").title = "Reconnecting…";
    $("connection").dataset.state = "reconnecting";
  };
  let resumeCursor;
  function recoverStream() {
    // A dispatched but unreadable frame may already have advanced Last-Event-ID.
    // Discard that source and match the server's retry delay on a fresh one.
    interrupted();
    events.close();
    state.eventStream = null;
    if (resumeCursor) Object.assign(state.config, resumeCursor);
    retryTimer = setTimeout(connect, 1500);
    scheduleList({attention: true});
    if (state.selected) scheduleDetail();
  }
  let previousApprovals = new Map();
  events.onmessage = message => {
    if (state.eventStream !== events) return;
    let batch;
    try { batch = JSON.parse(message.data); }
    catch { return recoverStream(); }
    if (!Number.isSafeInteger(batch?.seq) || batch.seq < 0
        || !Number.isSafeInteger(batch.completionSeq) || batch.completionSeq < 0
        || !Array.isArray(batch.events)) return recoverStream();
    state.transport?.received();
    resumeCursor = {eventCursor: batch.seq, completionCursor: batch.completionSeq};
    Object.assign(state.config, resumeCursor);
    state.frontendRefresh?.observe(batch.frontendAssetVersion);
    state.frontendRefresh?.updatePrompt();
    // Approvals are a snapshot of unclaimed requests. Batches between polls
    // omit the field, and each poll can repeat the same unanswered requests.
    const changedThreads = new Set();
    if (Array.isArray(batch.approvals)) {
      const current = new Map();
      for (const approval of batch.approvals) {
        const thread = approval.thread_id, value = JSON.stringify(approval);
        const previous = previousApprovals.get(approval.request_key);
        current.set(approval.request_key, {thread, value});
        if (previous?.value !== value) {
          changedThreads.add(thread);
          if (previous) changedThreads.add(previous.thread);
        }
      }
      for (const [key, previous] of previousApprovals) {
        if (!current.has(key)) changedThreads.add(previous.thread);
      }
      previousApprovals = current;
    }
    const approvalChanges = Array.from(changedThreads, thread_id => ({thread_id}));
    globalThis.agentCoordSpeech?.receive(batch.completions || []);
    globalThis.agentCoordPanes?.receive({...batch, approvals: approvalChanges});
    // Completions apply to every thread, including when this tab is hidden.
    for (const notification of [...(batch.completions || []), ...approvalChanges]) {
      const entry = state.conversations?.get(notification.thread_id);
      if (entry) entry.revision++;
    }
    notifications.receive(batch.completions || []);
    notifications.receive(batch.approvals || []);
    notifications.receive(batch.snoozes || []);
    // A notification can arrive after the request event was missed. Reconcile
    // the pending controls as well as notifying, even without an item event.
    if (batch.completions?.length || batch.snoozes?.length || changedThreads.size) scheduleList({attention: true});
    if (state.selected && (changedThreads.has(state.selected)
        || batch.completions?.some(row => row.thread_id === state.selected)
        || batch.snoozes?.some(row => row.thread_id === state.selected))) scheduleDetail();
    if (batch.reset) { for (const entry of state.conversations?.values() || []) entry.revision++; scheduleDetail(); }
    for (const event of batch.events) {
      if (event.method === "bridge/disconnected") { for (const entry of state.conversations?.values() || []) entry.revision++; showError(new Error("Codex disconnected. Restart Ribbon Field to reopen saved sessions.")); if (state.detail?.work_thread?.client === "codex" && state.detail) { state.detail.running = false; state.detailRefreshing = true; renderRequests(); } renderStatus(); }
      else applyEvent(event);
      if (changesThreadList(event)) scheduleList({attention: Boolean(event.requestKey)});
    }
    // A delivered batch shows the connection works again. Recover a failed
    // conversation read now, at most once in ten seconds, instead of leaving
    // it for the manual Retry.
    const failed = state.selected ? state.conversations?.get(state.selected) : null;
    if (failed?.refreshError && !failed.pending && !failed.retryTimer && Date.now() - (failed.streamRecoveryAt || 0) > 10000) {
      failed.streamRecoveryAt = Date.now();
      failed.refreshFailures = 0;
      scheduleDetail();
    }
  };
  function pageHidden(event) {
    globalThis.agentCoordEventsConnected = false;
    state.disconnectEvents();
    if (event.persisted && state.updateSubmissions) {
      // The page cache restores the same document with its old stream closed.
      window.addEventListener("pageshow", restored => {
        if (restored.persisted) {
          if (resumeCursor) Object.assign(state.config, resumeCursor);
          connect();
        }
      }, {once: true});
    }
  }
  window.addEventListener("pagehide", pageHidden, {once: true});
  state.disconnectEvents = () => {
    window.removeEventListener("pagehide", pageHidden);
    clearTimeout(retryTimer);
    state.eventStream?.close();
    state.eventStream = null;
    state.disconnectEvents = null;
  };
}
window.agentCoordReconnectEvents = (nextConfig, {closed = false} = {}) => {
  if (!state.config) return false;
  if (nextConfig && typeof nextConfig === "object") {
    for (const key of ["token", "visitTransport"]) {
      if (nextConfig[key] !== undefined) state.config[key] = nextConfig[key];
    }
    if (state.config.eventCursor == null && nextConfig.eventCursor != null) state.config.eventCursor = nextConfig.eventCursor;
    if (state.config.completionCursor == null && nextConfig.completionCursor != null) state.config.completionCursor = nextConfig.completionCursor;
  }
  const dead = !state.eventStream || state.eventStream.readyState === 2;
  if (closed || dead || !globalThis.agentCoordEventsConnected) connect();
  refreshBackgroundView({reconcile: true});
  return true;
};
window.addEventListener("agent-coord-native-reconnect", event => {
  window.agentCoordReconnectEvents(event.detail?.config, {closed: Boolean(event.detail?.closed)});
});
// Per-item provider events change the open conversation, not the inventory.
// They arrive several times a second; the five-second metadata refresh still
// picks up their side effects, such as the last tool on a card. Provider
// requests keep refreshing because they change attention.
const conversationOnlyEvents = new Set(["thread/usage/updated", "thread/tokenUsage/updated", "turn/diff/updated",
  "turn/plan/updated", "account/rateLimits/updated", "deprecationNotice", "mcpServer/startupStatus/updated", "warning"]);
function changesThreadList(event) {
  if (event.requestKey) return true;
  const method = event.method || "";
  return !conversationOnlyEvents.has(method) && !method.startsWith("item/") && !method.startsWith("hook/")
    && !method.endsWith("/delta") && !method.endsWith("/outputDelta");
}
function newProject() {
  $("project-form").reset();
  $("project-error").hidden = true;
  $("project-dialog").showModal();
  $("project-name").focus();
}
$("add-group").onclick = $("create-project").onclick = $("welcome-project").onclick = newProject;
$("project-form").onsubmit = event => {
  event.preventDefault();
  action(async () => {
    const name = $("project-name").value.trim();
    if (!name) throw new Error("Enter a group name.");
    const project = await api("projects", {name, cwd: state.folders.selected.cwd});
    $("project-dialog").close();
    await refreshList();
    await savedViews.openGroup(project.id);
  }, $("save-project"));
};
function assignmentFields(prefix) {
  for (const field of ["repository", "project"]) {
    const creating = $(prefix + "-" + field).value === "__new__";
    $(prefix + "-" + field + "-input").hidden = !creating;
    $(prefix + "-" + field + "-value").required = creating;
  }
}
async function fillAssignments(prefix, thread = null) {
  state.organization = await api("organization");
  const repository = $(prefix + "-repository"), project = $(prefix + "-project");
  repository.replaceChildren(new Option("No repository", ""));
  if (!thread) repository.prepend(new Option("Detect from workspace", "__auto__"));
  for (const item of state.organization.repositories) repository.append(new Option(item.name + " · " + item.root, item.id));
  repository.append(new Option("Add a repository…", "__new__"));
  project.replaceChildren(new Option("No group", ""));
  for (const item of state.organization.projects) {
    const suffix = item.cwd && item.cwd !== (thread?.project_cwd || thread?.cwd || state.folders?.selected?.cwd)
      ? " · " + (item.cwd.split("/").filter(Boolean).pop() || item.cwd) : "";
    project.append(new Option(item.name + suffix + (savedViews?.isGroupHidden(item.id, item.cwd) ? " · Hidden" : ""), item.id));
  }
  project.append(new Option("Create a group…", "__new__"));
  repository.value = thread ? thread.repository_id || "" : "__auto__";
  if (!thread) {
    const filteredRepository = $("repository").value;
    if (filteredRepository === threadOrganization.NONE) repository.value = "";
    else if (state.organization.repositories.some(item => item.id === filteredRepository)) repository.value = filteredRepository;
  }
  const filteredProject = $("project").value;
  project.value = thread ? thread.project_id || "" : state.organization.projects.some(item => item.id === filteredProject) ? filteredProject : "";
  for (const field of ["repository", "project"]) $(prefix + "-" + field + "-value").value = "";
  $(prefix + "-organization-error").hidden = true;
  assignmentFields(prefix);
}
async function assignmentPayload(prefix, thread) {
  const body = {};
  for (const field of ["project"]) {
    let value = $(prefix + "-" + field).value;
    if (value === "__auto__") continue;
    if (value === "__new__") {
      const input = $(prefix + "-" + field + "-value").value;
      const record = await api(field === "repository" ? "repositories" : "projects",
        field === "repository" ? {path: input} : {name: input, cwd: thread?.project_cwd || thread?.cwd || state.folders.selected.cwd});
      value = record.id;
    }
    body[field + "_id"] = value || null;
  }
  return body;
}
for (const prefix of ["edit"]) {
  for (const field of ["repository", "project"]) $(prefix + "-" + field).onchange = () => assignmentFields(prefix);
}
let organizationThread = null;
let assigningWorkspaceThread = null;
async function openWorkspaceProjectMove(thread) {
  if (!thread) return;
  assigningWorkspaceThread = thread;
  $("workspace-project-thread").textContent = thread.title;
  state.workspaceProjects = (await api("workspace-projects")).data;
  $("workspace-project-choice").replaceChildren(...state.workspaceProjects.map(project => new Option(project.name, project.id)));
  $("workspace-project-choice").value = thread.workspace_project_id || state.workspaceProjects[0]?.id || "";
  $("workspace-project-error").hidden = true;
  $("workspace-project-dialog").showModal();
}
async function submitWorkspaceProjectMove() {
  const thread = assigningWorkspaceThread;
  if (!thread) return;
  try {
    const updated = await api(threadPath(thread.thread_id), {workspace_project_id: $("workspace-project-choice").value});
    for (const item of state.sessions || []) if (item.thread_id === thread.thread_id) Object.assign(item, updated);
    if (state.detail?.work_thread.thread_id === thread.thread_id) Object.assign(state.detail.work_thread, updated);
    $("workspace-project-dialog").close();
    const target = state.workspaceProjects.find(project => project.id === updated.workspace_project_id);
    if (state.selected === thread.thread_id && target?.default_cwd) {
      await openProjectDirectory(target.default_cwd, {forConversation: true, projectId: target.id});
      await select(thread.thread_id);
    } else await refreshList();
  } catch (error) {
    $("workspace-project-error").textContent = error.message;
    $("workspace-project-error").hidden = false;
  }
}
$("assign-workspace-project").onclick = () => action(onHeaderThread(openWorkspaceProjectMove));
$("workspace-project-form").onsubmit = event => {event.preventDefault(); action(submitWorkspaceProjectMove, $("save-workspace-project"));};

let movingThread = null;

function openThreadMove(thread) {
  if (thread?.thread_id === "new-session") return state.folderPicker.choose({workingDirectory: true});
  if (threadMoveUnavailable(thread)) return;
  movingThread = thread;
  $("move-thread-directory").value = "";
  $("move-thread-projects").replaceChildren(...(state.folders?.projects || [])
    .filter(project => project.cwd !== thread.project_cwd).map(project => new Option(project.cwd, project.cwd)));
  $("move-thread-error").hidden = true;
  $("move-thread-dialog").showModal();
  $("move-thread-directory").focus();
}
async function submitThreadMove() {
  const thread = movingThread;
  if (!thread || state.threadMoveSubmitting) return;
  state.threadMoveSubmitting = thread.thread_id;
  try {
    const moved = await api(threadPath(thread.thread_id) + "/move", {cwd: $("move-thread-directory").value.trim()});
    $("move-thread-dialog").close();
    if (state.selected === thread.thread_id) {
      await select(thread.thread_id);
    } else await refreshList();
  } catch (error) {
    $("move-thread-error").textContent = error.message;
    $("move-thread-error").hidden = false;
  } finally {
    state.threadMoveSubmitting = null;
  }
}
$("draft-instructions").onclick = () => action(editDraftInstructions);
$("status-instructions").onclick = () => {
  const {selected, navigationRevision, newSessionDraft} = state;
  return action(() => state.threadInstructions.inspect(selected, state.detail?.session?.client,
    () => state.selected === selected && state.navigationRevision === navigationRevision &&
      state.newSessionDraft === newSessionDraft));
};
$("draft-working-directory").onclick = () => action(() => state.folderPicker.choose({workingDirectory: true, initialPath: state.newSessionDraft?.session.cwd}));
$("move-thread").onclick = () => action(onHeaderThread(openThreadMove, {draft: true}));
$("move-thread-form").onsubmit = event => {
  event.preventDefault();
  action(submitThreadMove, $("save-thread-move"));
};
$("organize-thread").onclick = () => action(onHeaderThread(organizeThread, {draft: true}), $("organize-thread"));
$("quiet-thread").onclick = () => action(onHeaderThread(toggleThreadQuiet), $("quiet-thread"));
$("collapse-background").onclick = () => action(onHeaderThread(toggleBackgroundActivity), $("collapse-background"));
// Roles: the user names positions and appoints the conversations that hold them.
let roleThread = null;
async function openRoleDialog(thread) {
  if (!thread) return;
  const roles = (await api("roles")).data;
  roleThread = thread; state.roles = roles;
  $("role-names").replaceChildren(...roles.map(role => new Option(role.name, role.name)));
  $("role-name").value = thread.role?.name || "";
  $("vacate-role").hidden = !thread.role;
  if (thread.role) $("vacate-role").textContent = "Remove from " + thread.role.name;
  $("role-error").hidden = true;
  describeRoleChoice();
  $("role-dialog").showModal();
  $("role-name").focus();
}
function matchingRole() {
  const name = $("role-name").value.trim().replace(/\s+/g, " ").toLowerCase();
  return (state.roles || []).find(role => role.name.toLowerCase() === name);
}
function plural(count, one, many) { return count + " " + (count === 1 ? one : many); }
function describeRoleChoice() {
  const role = matchingRole(), note = $("role-current"), holder = role?.holder_session_id;
  note.hidden = !role || holder === roleThread?.thread_id;
  if (role && holder) note.textContent = "Held by " + (role.holder_title || "another conversation") + ". " +
    (role.agent_count ? plural(role.agent_count, "agent", "agents") + " will report to this conversation instead." : "It has no agents.");
  else if (role) note.textContent = "Vacant." + (role.user_supervised_count
    ? " " + plural(role.user_supervised_count, "agent waiting for this role", "agents waiting for this role") + " will report to this conversation." : "");
  $("save-role").textContent = role || !$("role-name").value.trim() ? "Assign role" : "Create and assign";
}
function roleOutcome(text, result) {
  const moved = result.moved_thread_ids?.length || 0, deferred = result.deferred_thread_ids?.length || 0;
  return text + (moved ? " " + plural(moved, "agent", "agents") + " moved." : "") +
    (deferred ? " " + plural(deferred, "busy agent moves", "busy agents move") + " when " + (deferred === 1 ? "its turn ends." : "their turns end.") : "");
}
async function saveRole(sessionId) {
  const thread = roleThread;
  if (!thread) return;
  let created = null;
  try {
    let role = matchingRole();
    if (sessionId && !role) role = created = await api("roles", {name: $("role-name").value});
    const target = sessionId ? role : thread.role;
    let result;
    try { result = await api("roles/" + encodeURIComponent(target.role_id) + "/holder", {session_id: sessionId}); }
    catch (error) {
      // A role created for this assignment is removed when the assignment fails.
      if (created) await api("roles/" + encodeURIComponent(created.role_id) + "/delete", {}).catch(() => {});
      throw error;
    }
    $("role-dialog").close();
    state.threadActions.notify("role:" + target.role_id, roleOutcome(sessionId
      ? thread.title + " now holds " + result.name + "." : thread.title + " no longer holds " + result.name + "; its agents report to you.", result));
    await refreshList();
  } catch (error) {
    $("role-error").textContent = error.message;
    $("role-error").hidden = false;
  }
}
$("role-name").oninput = describeRoleChoice;
$("role-form").onsubmit = event => {
  event.preventDefault();
  if (matchingRole()?.holder_session_id === roleThread?.thread_id) { $("role-dialog").close(); return; }
  action(() => saveRole(roleThread.thread_id), $("save-role"));
};
$("vacate-role").onclick = () => action(() => saveRole(null), $("vacate-role"));
// Supervisors: the user gives one agent a new supervising conversation.
let supervisorThread = null;
function openSupervisorDialog(thread) {
  supervisorThread = thread;
  const choices = (state.sessions || []).filter(item => item.browser_session && item.attention !== "archived"
    && item.thread_id !== thread.thread_id && item.thread_id !== thread.supervisor_thread_id);
  $("supervisor-choice").replaceChildren(...choices.map(item => new Option(item.title, item.thread_id)));
  $("save-supervisor").disabled = !choices.length;
  $("supervisor-error").textContent = choices.length ? "" : "No other open app conversation can supervise this agent.";
  $("supervisor-error").hidden = !!choices.length;
  $("supervisor-dialog").showModal();
  $("supervisor-choice").focus();
}
$("supervisor-form").onsubmit = event => {
  event.preventDefault();
  action(async () => {
    const thread = supervisorThread, select = $("supervisor-choice");
    try {
      const result = await api(threadPath(thread.thread_id) + "/supervisor", {session_id: select.value});
      $("supervisor-dialog").close();
      const name = select.selectedOptions[0]?.textContent || "the chosen conversation";
      state.threadActions.notify("supervisor:" + thread.thread_id, result.deferred_thread_ids.length
        ? thread.title + " reports to " + name + " when its turn ends." : thread.title + " now reports to " + name + ".");
      await refreshList();
    } catch (error) {
      $("supervisor-error").textContent = error.message;
      $("supervisor-error").hidden = false;
    }
  }, $("save-supervisor"));
};
// Stops: one user action lifts deliberate Stops; supervisors decide what restarts.
async function openStopsDialog() {
  const stopped = (await api("stops")).data;
  const titles = new Map((state.sessions || []).map(thread => [thread.thread_id, thread.title]));
  const rows = stopped.map(item => {
    const label = node("label", null, "stops-row"), box = node("input");
    box.type = "checkbox"; box.value = item.thread_id; box.checked = true;
    const copy = node("span", null, "stops-copy");
    copy.append(node("span", item.title, "stops-title"), node("small", item.supervisor
      ? "Supervised by " + (titles.get(item.supervisor) || "another agent")
      : "No supervising agent · restart it yourself", "muted"));
    label.append(box, copy);
    return label;
  });
  $("stops-list").replaceChildren($("stops-list").querySelector("legend"), ...rows);
  if (!rows.length) $("stops-list").append(node("p", "No conversations are stopped.", "muted"));
  $("release-stops").disabled = !rows.length;
  $("stops-error").hidden = true;
  $("stops-dialog").showModal();
}
$("release-stops-open").onclick = () => action(openStopsDialog, $("release-stops-open"));
$("stops-form").onsubmit = event => {
  event.preventDefault();
  action(async () => {
    const ids = [...$("stops-list").querySelectorAll("input:checked")].map(box => box.value);
    if (!ids.length) { $("stops-error").textContent = "Choose at least one conversation."; $("stops-error").hidden = false; return; }
    try {
      const result = await api("stops/release", {thread_ids: ids});
      $("stops-dialog").close();
      const released = result.released_thread_ids.length, notified = result.notified_supervisors.length;
      state.threadActions.notify("stops", "Released " + plural(released, "conversation", "conversations") + "." +
        (notified ? " " + plural(notified, "supervising agent was", "supervising agents were") + " notified." : "") +
        (result.skipped.length ? " " + plural(result.skipped.length, "was", "were") + " no longer stopped." : ""));
      await refreshList();
    } catch (error) {
      $("stops-error").textContent = error.message;
      $("stops-error").hidden = false;
    }
  }, $("release-stops"));
};
async function organizeThread(thread) {
  if (!thread) return;
  const selected = state.selected;
  await fillAssignments("edit", thread);
  if (state.selected !== selected) return;
  organizationThread = thread;
  $("organization-workspace").textContent = "Project: " + (thread.project_cwd || thread.cwd);
  $("organization-dialog").showModal();
  $("edit-project").focus();
}
$("organization-form").onsubmit = event => {
  event.preventDefault();
  action(async () => {
    const thread = organizationThread, id = thread.thread_id, values = await assignmentPayload("edit", thread);
    const draft = id === "new-session" && state.newSessionDraft?.work_thread === thread ? state.newSessionDraft : null;
    if (id === "new-session" && !draft) throw new Error("This draft changed. Open the group editor again.");
    if (draft && !draft.createdId) { Object.assign(draft.session, values); Object.assign(draft.work_thread, values); }
    else await api(threadPath(draft?.createdId || id), values);
    savedViews?.showGroup(values.project_id, thread.project_cwd || thread.cwd);
    $("organization-dialog").close();
    if (state.selected === id) { if (draft && !draft.createdId) renderStatus(); else await refreshThread(); }
    await refreshList();
  }, $("save-organization"));
};
function isSessionDraft() { return state.selected === "new-session" && !!state.newSessionDraft; }
// Header actions change the conversation the header shows. While another
// conversation is opening, the detail still belongs to the previous one, and
// a new-session draft is not yet a conversation the server can change. Only
// group and working-directory choices apply to a draft.
function headerThread({draft = false} = {}) {
  const work = state.detail?.work_thread;
  if (!work || work.thread_id !== state.selected) return null;
  return draft || work.thread_id !== "new-session" ? work : null;
}
function headerTargetCurrent(target) {
  return target && target.revision === state.navigationRevision &&
    target.thread.thread_id === state.selected && target.thread.thread_id === state.detail?.work_thread?.thread_id;
}
function onHeaderThread(fn, {draft = false} = {}) {
  return () => {
    const target = state.headerActivation || state.headerPointerActivation || state.headerTarget;
    if (headerTargetCurrent(target) && (draft || target.thread.thread_id !== "new-session")) return fn(target.thread);
  };
}
function guardHeaderGesture(event) {
  const button = event.target.closest("button");
  const header = button?.matches(".thread-menu-action, #thread-actions, #mobile-chat-actions, #desktop-new-window");
  if (!header && !button?.matches(".card-more, .tl-options")) return;
  if (event.type === "pointerdown") {
    state.threadGesture = {button, target: state.headerTarget, selection: state.selected, revision: state.navigationRevision};
    return;
  }
  const gesture = state.threadGesture;
  state.threadGesture = null;
  if (event.detail <= 0 || gesture?.button !== button) return;
  if (gesture.selection !== state.selected || gesture.revision !== state.navigationRevision ||
      header && !headerTargetCurrent(gesture.target)) {
    event.preventDefault();
    event.stopImmediatePropagation();
    return;
  }
  if (header) {
    state.headerPointerActivation = gesture.target;
    queueMicrotask(() => { state.headerPointerActivation = null; });
  }
}
function composerDraftId(id = state.selected) {
  return id === "new-session" ? state.newSessionDraft?.draftId || id : id;
}
function composerScheduleRecipient() {
  // A failed first send may leave a created thread behind the draft editor.
  return state.selected === "new-session" ? state.newSessionDraft?.createdId || null : state.selected;
}
function sessionBusy(id = state.selected) {
  const key = id === "new-session" && state.newSessionDraft ? state.newSessionDraft : id;
  return !!state.busy || !!state.modelSaving?.has(key) || !!state.transferLocks?.has(id) || !!state.sending?.has(key);
}
function modelValue(client, model) { return JSON.stringify([client, model || ""]); }
function defaultsKey(session) {
  return JSON.stringify([session.client || "codex", session.cwd || state.detail?.work_thread?.cwd || state.config?.cwd, session.model || null]);
}
function effectiveSessionSettings(session) {
  const inherited = state.sessionDefaults?.get(defaultsKey(session)) || {};
  const models = state.modelCatalogs?.get(session.client || "codex") || [];
  const model = models.find(item => item.model === (inherited.model || session.model) || item.resolvedModel === inherited.model && inherited.model);
  return {...inherited, model: inherited.model || session.model, modelLabel: inherited.modelLabel || model?.displayName || inherited.model || session.model,
    effort: session.effort || inherited.effort, supportsEffort: inherited.supportsEffort ?? !!model?.supportedReasoningEfforts?.length};
}
async function loadSessionDefaults(session = state.detail?.session) {
  if (!session) return;
  const key = defaultsKey(session), cache = state.sessionDefaults ||= new Map(), loading = state.defaultsLoading ||= new Map();
  if (cache.has(key)) return cache.get(key);
  if (!loading.has(key)) {
    const [client, cwd, model] = JSON.parse(key);
    loading.set(key, api("session-defaults", {client, cwd, model}).then(result => {
      cache.set(key, {...result, unavailable: !result.model}); return result;
    }).catch(() => { cache.set(key, {unavailable: true}); }).finally(() => {
      loading.delete(key); renderStatus();
    }));
  }
  return loading.get(key);
}
function sessionModelClients() {
  return isSessionDraft() && !state.newSessionDraft.createdId ?
    ["codex", "claude", "antigravity", "kimi", "muse"] : [state.detail?.session?.client || "codex"];
}
async function updateDraftWorkingDirectory(cwd) {
  if (!isSessionDraft()) await newSession();
  const draft = state.newSessionDraft;
  if (!draft || draft.createdId) return;
  draft.session.cwd = cwd;
  Object.assign(draft.work_thread, {cwd, project_cwd: cwd});
  renderSessionSettings();
  renderFolders();
}
function selectDraftModel({client, model}) {
  const draft = state.newSessionDraft;
  if (!isSessionDraft() || draft.createdId || state.busy || state.detailRefreshing) return;
  if (draft.session.client !== client) {
    if (/^Permissions: /.test(draft.commandFeedback)) draft.commandFeedback = null;
    delete draft.session.permission_mode;
    delete draft.session.permission_modes;
    const remembered = draft.permissionChoices?.[client];
    if (remembered) draft.session.permission_mode = remembered.id;
  }
  Object.assign(draft.session, {client, model: model || null, effort: null});
  draft.work_thread.client = client;
  renderStatus();
}
function renderModelPicker() {
  const session = state.detail?.session, picker = $("model-picker");
  if (!session) { picker.disabled = true; globalThis.modelPicker?.sync(); renderEffortPicker(); return; }
  const draft = isSessionDraft(), client = session.client || "codex";
  const effective = effectiveSessionSettings(session);
  const clients = sessionModelClients();
  const catalogs = state.modelCatalogs ||= new Map();
  const saved = state.detail.transferReadSource === "saved";
  // Defaults fetched for an explicit model describe that choice alone.
  const configured = clients.map(provider => {
    const inherited = provider === client && (!session.model || session.model === "default");
    const settings = inherited ? effective : effectiveSessionSettings({...session, client: provider, model: null});
    if (settings.unavailable) return "Model unavailable";
    if (settings.modelLabel && settings.modelLabel !== "default") return settings.modelLabel;
    return inherited && !saved ? "Loading model…" : "";
  });
  const signature = JSON.stringify([clients, session.model, [...catalogs], configured, saved]);
  if (picker.dataset.signature !== signature) {
    picker.dataset.signature = signature;
    picker.replaceChildren();
    for (const [index, provider] of clients.entries()) {
      const group = node("optgroup"); group.label = provider === "muse" ? "Muse Code" : provider === "kimi" ? "Kimi Code" : provider === "antigravity" ? "Google Antigravity" : provider === "claude" ? "Claude Code" : "Codex";
      if (draft || !session.model || session.model === "default") {
        const name = configured[index];
        const option = new Option(name || "Configured model", modelValue(provider, ""));
        option.label = name ? "Follow configuration · " + name : "Follow configuration";
        group.append(option);
      }
      const models = catalogs.get(provider) || [];
      for (const model of models) group.append(new Option(model.displayName || model.model, modelValue(provider, model.model)));
      if (provider === client && session.model && !models.some(model => model.model === session.model)) {
        group.append(new Option(session.model, modelValue(provider, session.model)));
      }
      picker.append(group);
    }
  }
  picker.value = modelValue(client, session.model === "default" ? "" : session.model);
  picker.disabled = sessionBusy() || state.detailRefreshing || !!state.detail.running || state.detail.work_thread?.attention === "archived" || !!state.newSessionDraft?.createdId && draft;
  const errors = clients.filter(provider => state.modelErrors?.has(provider));
  $("model-picker-status").textContent = errors.length ? errors.map(provider => (provider === "muse" ? "Muse Code" : provider === "kimi" ? "Kimi" : provider === "antigravity" ? "Antigravity" : provider === "claude" ? "Claude Code" : "Codex") + " models unavailable").join(" · ") : "";
  if (["antigravity", "kimi", "muse"].includes(client) && state.modelErrors?.has(client)) $("model-picker-status").textContent = state.modelErrors.get(client);
  globalThis.modelPicker?.sync();
  renderEffortPicker(draft);
  // Looking up an inherited setting starts a provider RPC. A saved view can
  // display its stored choice immediately and resolve defaults on picker focus.
  if (!saved) loadSessionDefaults(session);
}
function renderEffortPicker(draft = false) {
  const session = state.detail?.session, picker = $("effort-picker");
  const effective = session ? effectiveSessionSettings(session) : {};
  const models = state.modelCatalogs?.get(session?.client || "codex") || [];
  const model = models.find(item => item.model === session?.model || item.model === effective.model || item.resolvedModel === effective.model && effective.model);
  const efforts = model?.supportedReasoningEfforts || [];
  const inheritedEffort = session && state.sessionDefaults?.get(defaultsKey(session))?.effort;
  const signature = JSON.stringify([session?.effort, efforts, effective, inheritedEffort, draft]);
  const changed = picker.dataset.signature !== signature;
  if (changed) {
    picker.dataset.signature = signature;
    picker.dataset.configuredEffort = inheritedEffort || "";
    picker.replaceChildren(new Option(inheritedEffort ? inheritedEffort + " (configured)" :
      effective.unavailable ? "Effort unavailable" : effective.model && !effective.supportsEffort ? "Model default" : "Loading effort…", ""));
    for (const effort of efforts) picker.append(new Option(effort.reasoningEffort, effort.reasoningEffort));
    if (session?.effort && !efforts.some(item => item.reasoningEffort === session.effort)) {
      const saved = new Option(session.effort, session.effort);
      saved.disabled = true;
      picker.append(saved);
    }
  }
  picker.value = session?.effort || "";
  picker.disabled = $("model-picker").disabled || !efforts.length;
  const trigger = $("effort-trigger");
  trigger.hidden = !efforts.length;
  trigger.title = efforts.length ? "Reasoning effort for the next message" : "This model has no configurable reasoning effort";
  globalThis.effortPicker?.sync(state.modelSaving?.has(state.selected));
  // The picker caches by options and selection. Switching surfaces can leave
  // both unchanged, so restore the ordinary label even on a picker cache hit.
  if (changed && trigger.firstElementChild) {
    const name = trigger.firstElementChild;
    name.classList.toggle("draft-effort-value", !!(draft && effective.effort));
    if (!picker.value && inheritedEffort)
      name.textContent = draft ? inheritedEffort : picker.selectedOptions[0].textContent;
  }
}
async function changeSessionEffort() {
  const id = state.selected, draft = isSessionDraft(), effort = $("effort-picker").value || null;
  const key = draft ? state.newSessionDraft : id;
  if ($("effort-picker").disabled || sessionBusy(id) || state.detail?.running || draft && state.newSessionDraft.createdId) return;
  (state.modelSaving ||= new Set()).add(key);
  renderStatus();
  try {
    if (draft) state.newSessionDraft.session.effort = effort;
    else {
      const session = await api(sessionPath(id), {effort});
      if (state.selected === id && state.detail) state.detail.session = session;
    }
  } finally { state.modelSaving.delete(key); renderStatus(); }
}
$("effort-picker").onchange = () => action(changeSessionEffort);
$("effort-picker").onfocus = () => loadSessionModels({refresh: true});
async function loadModelCatalog(client, {refresh = false} = {}) {
  const catalogs = state.modelCatalogs ||= new Map(), loading = state.modelLoading ||= new Map();
  const errors = state.modelErrors ||= new Map();
  if (!refresh && catalogs.has(client) && !loading.has(client)) return catalogs.get(client);
  if (!loading.has(client)) {
    loading.set(client, api("models?client=" + encodeURIComponent(client)).then(result => {
      catalogs.set(client, result.data); errors.delete(client);
      return result.data;
    }).catch(error => { errors.set(client, error.message); throw error; })
      .finally(() => { loading.delete(client); renderModelPicker(); }));
  }
  return loading.get(client);
}
async function loadSessionModels({refresh = false} = {}) {
  const clients = sessionModelClients();
  // Opening either menu rechecks native access; retain choices while loading
  // and share the request with the other picker and slash autocomplete.
  await Promise.all([loadSessionDefaults(), ...clients.map(client => loadModelCatalog(client, {refresh}).catch(() => {}))]);
}
async function changeSessionModel() {
  const id = state.selected, [client, model] = JSON.parse($("model-picker").value);
  const draft = isSessionDraft(), key = draft ? state.newSessionDraft : id;
  if (sessionBusy(id) || state.detailRefreshing || state.detail?.running || draft && state.newSessionDraft.createdId) return;
  if (draft) { selectDraftModel({client, model}); await loadSessionDefaults(); return; }
  (state.modelSaving ||= new Set()).add(key);
  try {
    const session = await api(sessionPath(id), {model});
    if (state.selected === id && state.detail) state.detail.session = session;
  } finally { state.modelSaving.delete(key); renderStatus(); }
}
$("model-picker").onchange = () => action(changeSessionModel);
$("model-picker").onfocus = () => loadSessionModels({refresh: true});
async function newSession() {
  state.mobileChat?.close();
  if (!state.config || state.choosingSessionFolder) return;
  let body = state.newSessionDraft?.session;
  if (!body) {
    body = sessionContext();
    if (!body.cwd) {
      state.choosingSessionFolder = true;
      try {
        if (!await state.folderPicker.choose({navigate: false})) return;
        body = {...body, cwd: state.folders.selected.cwd, workspace_project_id: state.folders.selected.id};
        renderFolders();
      } finally { state.choosingSessionFolder = false; }
    }
  }
  // "Send quietly" chosen in a conversation does not carry into a draft.
  if (state.selected !== "new-session") state.quietNext = false;
  goHome({restoreDispatcher: false});
  // A fresh draft re-reads configuration changed outside the app.
  if (!state.newSessionDraft) state.sessionDefaults?.clear();
  const defaults = globalThis.NewSessionDefaults?.read() || {client: "codex", model: null, effort: null, yolo: false};
  state.newSessionDraft ||= {
    draftId: "new-session:" + (state.draftSequence = (state.draftSequence || 0) + 1),
    session: {...body, ...defaults},
    work_thread: {thread_id: "new-session", title: "New session", ...body, project_cwd: body.cwd, client: defaults.client, browser_session: true, attention: "now", links: []},
    thread: {turns: []}, requests: [], queuedMessages: [], running: false,
  };
  state.selected = "new-session";
  state.updateSubmissions?.select(null);
  if (!state.paneMode) state.activity?.select(null);
  state.scratchpad?.select(null);
  state.detail = state.newSessionDraft;
  state.threadTabs?.open(state.newSessionDraft.work_thread);
  state.detailRefreshing = false;
  state.titleEdit = null;
  $("message").value = state.drafts.get("new-session") || "";
  $("welcome").hidden = true;
  $("conversation").hidden = false;
  $("conversation").classList.add("session-draft");
  state.agentTreeController?.bind();
  if (typeof layoutContext === "function") layoutContext();
  $("page-location").textContent = "New session";
  state.timelineThread = null;
  $("timeline").replaceChildren();
  state.timelineScroll?.reset();
  $("requests").replaceChildren(); delete $("requests").dataset.signature;
  $("thread-context").hidden = true;
  renderTitle(); renderQueuedMessages(); renderStatus();
  navigation?.remember();
  $("message").focus();
  // Each provider loads independently; an unavailable CLI cannot block the other.
  await loadSessionModels();
}
async function sendSessionDraft(text, images, mentions = [], {quiet = false} = {}) {
  const input = $("message"), doc = input.ownerDocument;
  const hadComposerFocus = doc?.activeElement === input;
  const navigationRevision = state.navigationRevision;
  let restoreFocus = false, focusRevision;
  const draft = state.newSessionDraft;
  const parts = text.trim().split(/\s+/), command = parts[0].toLowerCase();
  if (!draft.createdId && ["/permissions", "/yolo"].includes(command)) {
    if (images.length) throw new Error("Remove attached images before using chat configuration commands.");
    if (command === "/yolo" && parts.length !== 1)
      throw new Error("Use /yolo without arguments. Use /permissions default to turn it off.");
    if (command === "/permissions" && (parts.length > 2 || parts.length === 2 && !["default", "yolo"].includes(parts[1].toLowerCase())))
      throw new Error("Use /permissions default or /permissions yolo.");
    if (command === "/yolo" || parts.length === 2) {
      draft.session.yolo = command === "/yolo" || parts[1].toLowerCase() === "yolo";
      delete draft.session.permission_mode; delete draft.session.permission_modes;
      if (draft.permissionChoices) delete draft.permissionChoices[draft.session.client];
    }
    draft.commandFeedback = draft.session.permission_mode ? "Permissions: " + sessionPermissionLabel(draft.session) + " — applies to the next message."
      : draft.session.yolo
      ? "Permissions: yolo — full machine access without approval prompts. Use /permissions default to turn it off."
      : "Permissions: default — approval prompts enabled. Use /yolo to enable full machine access.";
    input.value = "";
    if (typeof persistentConversationCache !== "undefined") persistentConversationCache.saveDraft("new-session", "");
    else state.drafts.delete("new-session");
    state.mentions?.sent(draft.draftId || "new-session", text, mentions);
    renderStatus();
    return;
  }
  const cwd = state.projectCwd || draft.session.cwd, draftId = draft.draftId || "new-session";
  if (!draft.createdId) {
    const settings = {...draft.session};
    const binding = globalThis.ThreadInstructions ? ThreadInstructions.normalized(draft.binding) : {};
    if (binding.system_instructions || binding.primary_agent) {
      // Never drop a selection silently: an unsupported choice stops the send.
      const problem = await state.threadInstructions.check(draft);
      if (problem) throw new Error(problem);
      Object.assign(settings, binding);
    }
    if (settings.permission_mode) delete settings.yolo;
    if (quiet) settings.quiet = true;
    const result = await api("sessions", settings);
    draft.createdId = result.session.thread_id;
    draft.createdDetail = result;
    if (draft.session.project_id) savedViews?.showGroup(draft.session.project_id, draft.session.cwd);
  }
  const body = {message: text, windowId: state.sourceWindowId};
  if (quiet) body.quiet = true;
  if (mentions.length) body.mentions = mentions;
  if (images.length) body.images = images.map(({name, url}) => ({name, url}));
  state.reviewUI?.decorate(body, draftId);
  body.requestId ||= DispatchUI.requestKey(sessionStorage, draft.createdId, body);
  const result = await api(sessionPath(draft.createdId) + "/messages", body);
  sessionStorage.removeItem("dispatch-request:" + draft.createdId);
  // Creation and message acceptance already establish this conversation. Show
  // that state immediately while its full detail catches up in the background.
  const created = draft.createdDetail || {};
  const entry = conversationEntry(draft.createdId);
  entry.detail = {session: {...draft.session, ...created.session},
    work_thread: {...draft.work_thread, thread_id: draft.createdId, title: "Conversation", client: draft.session.client},
    thread: {...created.thread, turns: result.turn ? [result.turn] : created.thread?.turns || []},
    requests: [], queuedMessages: [], running: !!(result.turn || result.turnId), activeTurn: result.turn?.id || result.turnId || null};
  state.reviewUI?.sent(draftId);
  state.attachments?.sent(draftId, images);
  state.mentions?.sent(draftId, text, mentions);
  state.mentions?.move(draftId, draft.createdId);
  state.attachments?.move(draftId, draft.createdId);
  if (result.command) state.commandFeedback.set(draft.createdId, result.command.message);
  // Preserve edits typed while creation or sending was in flight.
  const current = state.newSessionDraft === draft;
  const saved = state.projectDrafts?.get(cwd);
  const remaining = current ? (isSessionDraft() ? $("message").value : state.drafts.get("new-session"))
    : saved?.detail === draft ? saved.text : "";
  if (remaining && remaining !== text) state.drafts.set(draft.createdId, remaining);
  if (saved?.detail === draft) state.projectDrafts.delete(cwd);
  if (current) {
    state.drafts.delete("new-session");
    state.newSessionDraft = null;
  }
  state.sending?.delete(draft);
  state.threadTabs?.replace("new-session", {thread_id: draft.createdId, title: "Conversation"}, {cwd});
  const destination = state.projectDestinations?.get(cwd);
  if (destination?.tab === "new-session") destination.tab = draft.createdId;
  if (current && state.selected === "new-session") {
    $("message").value = "";
    restoreFocus = !!result.command && hadComposerFocus && state.navigationRevision === navigationRevision;
    const selecting = select(draft.createdId, {focus: !result.command, refreshInventory: false});
    focusRevision = state.navigationRevision;
    await selecting.catch(error => showError(new Error("Your message was received, but the view could not refresh. " + error.message)));
  }
  refreshList({background: true}).catch(showError);
  // The first command replaces the draft, including inside a pane where select
  // does not focus the composer. Preserve any intervening navigation or click.
  if (restoreFocus && state.selected === draft.createdId && state.navigationRevision === focusRevision &&
      !$("composer").hidden && !input.disabled && doc.hasFocus() && !doc.querySelector("dialog[open]") &&
      [input, doc.body, doc.documentElement].includes(doc.activeElement)) input.focus({preventScroll: true});
}
$("new-session").onclick = $("welcome-new").onclick = () => action(newSession);
function filtersChanged() { savedViews?.persist(); navigation?.remember(); renderList(); }
$("view").onchange = () => action(async () => { await savedViews?.persist(); await refreshList(); });
for (const [id, placement] of [["show-now", "active"], ["show-later", "later"]]) $(id).onclick = () => {
  $("view").value = placement;
  renderClosedToggle();
  return $("view").onchange();
};
$("show-closed").onclick = () => {
  $("view").value = $("view").value === "archived" ? "active" : "archived";
  renderClosedToggle();
  return $("view").onchange();
};
$("repository").onchange = $("phase-filter").onchange = filtersChanged;
$("project").onchange = () => {
  const id = $("project").value;
  if (savedViews?.local(savedViews.current()) && id !== threadOrganization.NONE) {
    return action(() => savedViews.openGroup(id));
  }
  if (savedViews?.current().kind === "group") return action(() => savedViews.overview({project: id}));
  filtersChanged();
};
try { const saved = localStorage.getItem("agent-coord-group-by"); if (["phase", "domain", "repository", "project", "none"].includes(saved)) $("group-by").value = saved; } catch (_) { /* Preferences are optional. */ }
$("group-by").onchange = () => {
  if (!savedViews || savedViews.activeId === "all") {
    try { localStorage.setItem("agent-coord-group-by", $("group-by").value); } catch (_) { /* Preferences are optional. */ }
  }
  filtersChanged();
};
$("group-by-domain").onclick = () => {
  const control = $("group-by");
  control.value = control.value === "domain" ? "phase" : "domain";
  control.onchange();
};
$("search").oninput = filtersChanged;
conversationSearch = new ConversationSearch.Search({document, api, filters: () => ({
  show: $("view").value, phase: $("phase-filter").value, workspace_project_id: state.folders?.selected?.id || "",
  repository: $("repository").value, project: $("project").value}),
  presentation: () => state.overviewLayout?.mode === "list" ? "list" : "results",
  onMatches: () => renderList()});
function setChatExpanded(expanded) {
  expanded = Boolean(expanded && state.selected);
  if (expanded) setNavigation(false);
  document.body.classList.toggle("chat-expanded", expanded);
  layoutContext();
  const button = $("expand-chat"), label = expanded ? "Collapse chat" : "Expand chat";
  button.setAttribute("aria-pressed", String(expanded));
  button.setAttribute("aria-label", label);
  if (button.dataset) button.dataset.menuLabel = label;
  button.title = expanded ? label + " (Esc)" : label;
}
$("expand-chat").onclick = () => setChatExpanded(!document.body.classList.contains("chat-expanded"));
// Desktop lists the header's thread actions in one menu so they remain
// available in compact and expanded layouts; the mobile sheet shows them inline.
function headerMenuItems(target) {
  // Pair related commands in reading order. Visibility and availability still
  // belong to the original controls, including optional native actions.
  const groups = [
    ["desktop-new-window", "expand-chat", "rename-thread", "fork-thread"],
    ["park", "snooze-thread-button", "quiet-thread", "collapse-background"],
    ["organize-thread", "assign-workspace-project", "move-thread", "attach-sidecar"],
    ["thread-schedules", "thread-sidecars-toggle"],
    ["close-when-done", "close-thread"],
  ];
  const order = groups.flat();
  const {thread} = target;
  const detail = button => {
    if (button.id === "snooze-thread-button") {
      if (!thread.snoozed) return {label: "Set return time…"};
      const deadline = thread.snoozed_until;
      const scheduled = thread.attention === "later" && !thread.snooze_due && Number.isFinite(deadline) &&
        deadline > Date.now() / 1000 && Number.isFinite(new Date(deadline * 1000).getTime());
      return {label: "Change return time…", note: scheduled ? snoozeLabel(thread) : ""};
    }
    if (button.id === "park" && !thread.snooze_due) return {note: "No return time"};
    if (button.id === "close-thread" && button.textContent === "Stop and close") {
      return {note: thread.status === "needs input" ? "Ends the waiting turn" : "Interrupts the current turn"};
    }
    if (button.id === "close-when-done") {
      if (button.getAttribute("aria-pressed") === "true") return {note: button.disabled ? "" : "Cancel close on success"};
      if (!button.disabled) return {note: "On success only"};
      if (!state.detail?.running && button.textContent === "Close when done") return {note: "Requires a running task"};
    }
    if (button.id === "fork-thread" && button.disabled) {
      if (thread.attention === "archived") return {note: "Requires an open thread"};
      if (state.detail?.requests?.length) return {note: "Resolve pending requests"};
      if (state.detail?.running || ["running", "needs input"].includes(thread.status)) {
        return {note: "Unavailable during a turn"};
      }
    }
    if (button.id === "move-thread" && button.disabled && button.title) {
      if (thread.attention === "archived") return {note: "Reopen first"};
      return {note: threadMoveUnavailable(thread, {inbox: true}) || button.title};
    }
    return {};
  };
  return [...document.querySelectorAll(".session-actions .thread-menu-action, #desktop-new-window")].filter(button => !button.hidden)
    .sort((a, b) => order.indexOf(a.id) - order.indexOf(b.id))
    .map(button => ({sourceAction: button.id, section: String(groups.findIndex(group => group.includes(button.id))),
      label: button.getAttribute("aria-label") || button.dataset?.menuLabel || button.textContent,
      ...detail(button),
      title: button.title, disabled: button.disabled, run: () => {
        if (!headerTargetCurrent(target)) return;
        state.headerActivation = target;
        try { button.click(); }
        finally { state.headerActivation = null; }
      }}));
}
function headerMenuStatus(thread, items) {
  const close = items.find(item => item.sourceAction === "close-thread");
  if (close?.label === "Reopen") return "Closed";
  const activity = close?.label === "Stop and close"
    ? thread.status === "needs input" ? "Needs input" : "Working"
    : thread.status === "idle" && thread.attention === "now" ? "Idle" : "";
  const placement = thread.snooze_due ? "Reminder due" : thread.attention === "later" ? "Later" : "";
  return [activity, placement].filter(Boolean).join(" · ");
}
$("thread-actions").onclick = event => {
  // A same-thread refresh between pointerdown and click may have replaced
  // the source controls' state. Validate the gesture, then use their latest target.
  const target = state.headerTarget;
  if (!headerTargetCurrent(state.headerPointerActivation || target) || !headerTargetCurrent(target)) return;
  const items = headerMenuItems(target);
  state.threadActions.showMenu($("thread-actions"), target.thread.title || "Thread", items, event,
    {header: true, headerStatus: headerMenuStatus(target.thread, items)});
};
document.addEventListener("pointerdown", guardHeaderGesture, true);
document.addEventListener("click", guardHeaderGesture, true);
$("composer-more").onclick = event => {
  if (state.mobileChat?.matches && !state.mobileChat.docked) { event.preventDefault(); state.mobileChat.open("actions"); }
};
// These buttons also serve the compact sheet and dispatcher dock.
$("composer-tools").addEventListener("beforetoggle", event => {
  const inOptions = event.newState === "open" && !state.mobileChat?.docked;
  state.reviewUI?.renderLauncher(inOptions);
  const schedule = $("schedule-prompt");
  const label = inOptions ? "Schedule prompt…" : "Schedule prompt";
  schedule.querySelector(".mobile-action-label").textContent = label;
  schedule.setAttribute("aria-label", label);
});
function positionComposerTools() {
  const panel = $("composer-tools"), trigger = $("composer-more").getBoundingClientRect();
  if (!panel.matches(":popover-open")) return;
  const viewport = window.visualViewport;
  const left = viewport?.offsetLeft || 0, top = viewport?.offsetTop || 0;
  const width = viewport?.width || innerWidth, height = viewport?.height || innerHeight;
  const gap = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--chat-menu-gap"));
  panel.style.maxWidth = Math.max(0, width - 2 * gap) + "px";
  panel.style.maxHeight = Math.max(0, height - 2 * gap) + "px";
  const composer = $("composer").getBoundingClientRect();
  const editor = $("message"), draft = editor.getBoundingClientRect();
  const panelWidth = panel.offsetWidth;
  const right = Math.min(composer.right, left + width - gap);
  let x = Math.max(composer.left, Math.min(trigger.right, right) - panelWidth);
  let bottom = Math.min(trigger.top, top + height);
  // Bound text shaping on viewport changes. Longer drafts use the same
  // above-editor placement as multiline drafts without allocating a canvas.
  const measurementLimit = 512;
  const text = editor.value;
  if (text && draft.top < bottom - gap) {
    const context = text.length <= measurementLimit && !text.includes("\n")
      ? document.createElement("canvas").getContext("2d") : null;
    let textEnd = Infinity;
    if (context) {
      context.font = getComputedStyle(editor).font;
      textEnd = draft.left + context.measureText(text).width + gap;
    }
    if (textEnd + panelWidth <= right) x = Math.max(x, textEnd);
    else bottom = draft.top;
  }
  panel.style.left = Math.max(left + gap, Math.min(x, left + width - panelWidth - gap)) + "px";
  panel.style.top = Math.max(top + gap, bottom - panel.offsetHeight - gap) + "px";
}
$("composer-tools").addEventListener("toggle", event => {
  const open = event.newState === "open";
  $("composer-more").setAttribute("aria-expanded", String(open));
  if (!open) return;
  const panel = event.currentTarget;
  const observer = new ResizeObserver(positionComposerTools);
  observer.observe(panel);
  observer.observe($("composer"));
  window.addEventListener("resize", positionComposerTools);
  window.visualViewport?.addEventListener("resize", positionComposerTools);
  window.visualViewport?.addEventListener("scroll", positionComposerTools);
  panel.addEventListener("beforetoggle", () => {
    observer.disconnect();
    window.removeEventListener("resize", positionComposerTools);
    window.visualViewport?.removeEventListener("resize", positionComposerTools);
    window.visualViewport?.removeEventListener("scroll", positionComposerTools);
  }, {once: true});
  positionComposerTools();
});
$("composer-tools").addEventListener("click", event => {
  const button = event.target.closest("button");
  if (button && button.id !== "composer-quiet" && !button.disabled) $("composer-tools").hidePopover();
}, {capture: true});
// Help is in the top layer rather than inside either scrolling conversation region.
function showComposerTooltip() {
  if (state.mobileChat?.matches || !$("message").matches(":focus")) return;
  const tooltip = $("composer-tooltip");
  tooltip.textContent = $("composer-hint").textContent;
  tooltip.showPopover();
  const elapsed = $("turn-elapsed");
  const rect = (elapsed.hidden ? $("composer") : elapsed).getBoundingClientRect();
  const gap = parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--space-2"));
  tooltip.style.left = Math.max(gap, Math.min(rect.left, innerWidth - tooltip.offsetWidth - gap)) + "px";
  tooltip.style.top = Math.max(gap, rect.top - tooltip.offsetHeight - gap) + "px";
}
$("message").addEventListener("focus", showComposerTooltip);
for (const type of ["blur", "input"]) $("message").addEventListener(type, () => $("composer-tooltip").hidePopover());
window.addEventListener("resize", () => $("composer-tooltip").hidePopover());
document.addEventListener("scroll", () => $("composer-tooltip").hidePopover(), {capture: true, passive: true});
$("message").addEventListener("keydown", event => { if (event.key === "Escape") $("composer-tooltip").hidePopover(); });

function goHome({restoreDispatcher = true, rememberTab = true, preserveRollUp = false, render = true} = {}) {
  state.sidecars?.showThread(null, $("thread-sidecars-toggle"));
  state.projectScratchpad?.hideTab();
  state.navigationRevision = (state.navigationRevision || 0) + 1;
  state.dispatchRestore = restoreDispatcher;
  state.mobileChat?.close();
  if (!preserveRollUp) state.rollUp?.stop();
  if (state.paneMode) {
    const host = window.parent.agentCoordPanes;
    const index = host.layout?.groups.findIndex(group => group.includes(state.selected));
    if (index >= 0) host.close(index);
    return;
  }
  state.dispatchWorkspace?.hide();
  globalThis.agentCoordPanes?.leave();
  setChatExpanded(false);
  if (state.selected) state.drafts.set(state.selected, $("message").value);
  retainConversation();
  state.dispatchDock?.hide();
  state.selected = null; state.detail = null; state.titleEdit = null;
  state.updateSubmissions?.select(null);
  state.activity?.select(null);
  state.scratchpad?.select(null);
  state.asks?.showThread(null);
  state.threadTabs?.overview({remember: rememberTab});
  state.agentTreeController?.bind();
  state.detailRefreshing = false;
  if (navigation) navigation.remember();
  else history.replaceState(null, "", location.pathname + location.search);
  state.attachments?.highlight(false);
  notifications?.syncFocus();
  $("conversation").classList.remove("session-draft");
  $("conversation").hidden = true; $("welcome").hidden = false; $("page-location").textContent = "Overview";
  setNavigation(false);
  if (render) {
    renderList(); $("overview-title").focus({preventScroll: true});
    savedViews?.restoreScroll();
  }
}
function openProjectScratchpad() {
  if (!state.projectScratchpad?.available) return;
  goHome({restoreDispatcher: false});
  $("welcome").hidden = true;
  state.projectScratchpad.showTab();
  state.threadTabs?.scratchpad();
  $("page-location").textContent = "Scratchpad";
  navigation?.remember();
}
$("open-project-scratchpad").onclick = () => openProjectScratchpad();
$("back-home").onclick = goHome;
$("sidebar-inbox").onclick = goHome;
new MutationObserver(() => {
  $("sidebar-inbox").setAttribute("aria-current", $("welcome").hidden ? "false" : "page");
}).observe($("welcome"), {attributeFilter: ["hidden"]});
$("sidebar-search").onclick = () => { goHome(); $("search").focus(); $("search").select(); };
const sidebarProjects = $("sidebar-projects");
document.addEventListener("pointerdown", event => { if (!sidebarProjects.contains(event.target)) sidebarProjects.open = false; });
sidebarProjects.addEventListener("change", () => { sidebarProjects.open = false; });
sidebarProjects.addEventListener("keydown", event => {
  if (event.key === "Escape" && sidebarProjects.open) {
    event.preventDefault(); event.stopPropagation(); sidebarProjects.open = false; sidebarProjects.querySelector("summary").focus();
  }
});
$("open-settings").onclick = event => {
  event.preventDefault();
  if (window.agentCoordDesktop?.openSettings) { window.agentCoordDesktop.openSettings().catch(showError); return; }
  setNavigation(false);
  if (!$("settings-frame").getAttribute("src")) $("settings-frame").src = "/settings?embedded=1";
  $("settings-dialog").showModal();
};
window.addEventListener("message", event => {
  if (event.origin === location.origin && event.source === $("settings-frame").contentWindow && event.data?.type === "ribbon-field-close-settings") $("settings-dialog").close();
});
$("settings-dialog").addEventListener("close", () => {
  $("settings-frame").removeAttribute("src");
  const button = $("open-settings").getClientRects().length ? $("open-settings") : $("menu-toggle");
  button.focus({preventScroll: true});
});
const mobileNavigation = window.matchMedia("(max-width: 1024px)");
let sidebarCollapsed = false;
try { sidebarCollapsed = localStorage.getItem("agent-coord.sidebar-collapsed") === "true"; } catch { /* Storage may be unavailable. */ }
function setNavigation(open) {
  open = mobileNavigation.matches && open;
  const expanded = mobileNavigation.matches ? open : !sidebarCollapsed;
  const label = mobileNavigation.matches ? (open ? "Close navigation" : "Open navigation") : (expanded ? "Hide sidebar" : "Show sidebar");
  document.body.classList.toggle("navigation-open", open);
  document.body.classList.toggle("sidebar-collapsed", !mobileNavigation.matches && sidebarCollapsed);
  $("sidebar-backdrop").hidden = !open;
  $("menu-toggle").setAttribute("aria-expanded", String(expanded));
  $("menu-toggle").setAttribute("aria-label", label);
  $("menu-toggle").title = label;
  $("main").inert = open;
  if (open) $("sidebar-search").focus();
  else if (!expanded && $("sidebar").contains(document.activeElement)) $("menu-toggle").focus();
}
$("menu-toggle").onclick = () => {
  if (mobileNavigation.matches) {
    setNavigation(!document.body.classList.contains("navigation-open"));
  } else {
    sidebarCollapsed = !sidebarCollapsed;
    try { localStorage.setItem("agent-coord.sidebar-collapsed", String(sidebarCollapsed)); } catch { /* Keep the toggle usable without storage. */ }
    setNavigation(false);
  }
};
$("sidebar-backdrop").onclick = () => { setNavigation(false); $("menu-toggle").focus(); };
mobileNavigation.addEventListener("change", () => setNavigation(false));
setNavigation(false);
const compactContext = window.matchMedia("(max-width: 1100px)");
function setupAgentTree() {
  const records = new Map();
  let openThreads = [], closedThreads = [], familyThreads = [], pending, defaultPending = false;
  let familyClosedCount = 0, familyPartialClosed = false;
  const currentTab = () => state.threadTabs?.items.find(item => item.thread_id === state.threadTabs.selected);
  const controller = state.agentTreeController = {
    mode: "context", root: null, tree: AgentTree.graph([]),
    message(params) {
      if (this.mode === "agents" && !$("context-panel").hidden && !document.hidden && !isSessionDraft()) panel.message(params);
    },
    hasAgents(root = this.root) {
      if (!root || !this.tree.nodes.has(root)) return false;
      return this.childCount(root) > 0 || state.selected !== root && this.tree.family(root).includes(state.selected);
    },
    inventory(open, closed) {
      openThreads = open;
      if (closed) closedThreads = closed;
      this.update();
      if (this.mode === "agents" && state.selected && !isSessionDraft()) this.load().catch(showError);
    },
    hydrate(id, result) {
      if (!result || !Array.isArray(result.data) || isSessionDraft() || !state.selected || (this.root !== id && state.selected !== id)) return;
      const nextPartial = Boolean(result.partial_closed);
      const nextClosedCount = Number.isInteger(result.closed_browser_count) ? result.closed_browser_count : 0;
      const showingClosed = Boolean(panel.views?.get(result.root_thread_id)?.showClosed);
      if (nextPartial && showingClosed && familyThreads.length && !familyPartialClosed) {
        const refreshedById = new Map(result.data.map(item => [item.thread_id, item]));
        familyThreads = [
          ...familyThreads.map(item => refreshedById.get(item.thread_id) || item),
          ...result.data.filter(item => !familyThreads.some(existing => existing.thread_id === item.thread_id)),
        ];
        familyClosedCount = Math.max(familyClosedCount, nextClosedCount);
      } else {
        familyThreads = result.data;
        familyPartialClosed = nextPartial;
        familyClosedCount = nextClosedCount;
        if (nextPartial && showingClosed) this.load().catch(() => {});
      }
      const family = AgentTree.graph(familyThreads);
      const hasAgents = family.openDescendants(result.root_thread_id).length > 0 ||
        state.selected !== result.root_thread_id && family.family(result.root_thread_id).includes(state.selected);
      if (hasAgents || currentTab()?.tree_root)
        state.threadTabs?.setTree(hasAgents ? result.root_thread_id : null, hasAgents && this.mode === "agents" && !$("context-panel").hidden);
      this.update(); state.listSignature = ""; renderList();
    },
    async load() {
      if (isSessionDraft() || state.selected === "new-session") return;
      const id = this.root || state.selected;
      if (!id || id === "new-session") return;
      if (pending?.id === id) return pending.promise;
      const request = {id}; pending = request;
      request.promise = api(threadPath(id) + "/agent-tree").then(result => {
        this.hydrate(id, result);
      }).finally(() => { if (pending === request) pending = null; });
      return request.promise;
    },
    update(work) {
      if (work && work.thread_id !== "new-session") records.set(work.thread_id, work);
      // Inventory wins over old detail snapshots, except for the displayed agent.
      const family = new Map(familyThreads.map(t => [t.thread_id, t]));
      const all = [...records.values(), ...familyThreads, ...closedThreads, ...openThreads].map(t =>
        family.has(t.thread_id) ? {...t, agent_parent_id: family.get(t.thread_id).agent_parent_id} : t);
      if (state.detail?.work_thread?.thread_id === state.selected && !isSessionDraft() && state.selected !== "new-session") {
        const work = state.detail.work_thread, relationship = family.get(work.thread_id);
        all.push(relationship ? {...work, agent_parent_id: relationship.agent_parent_id} : work);
      }
      this.tree = AgentTree.graph(all);
      this.revision = (this.revision || 0) + 1;
      const breadcrumbHost = $("agent-breadcrumb");
      const canRenderBreadcrumb = breadcrumbHost && typeof breadcrumbHost.replaceChildren === "function" && typeof document?.createElement === "function";
      if (!state.selected || isSessionDraft() || state.selected === "new-session") {
        this.root = null;
        if (canRenderBreadcrumb) { breadcrumbHost.hidden = true; breadcrumbHost.replaceChildren(); }
        $("panel-agents").hidden = true;
        $("panel-context").hidden = true;
        $("context-info").setAttribute("role", "region");
        $("conversation").classList.remove("has-agent-tree");
        if (this.mode === "agents") this.setMode("context", false);
        return;
      }
      const tab = currentTab();
      const selectedRoot = this.tree.root(state.selected);
      const tabRoot = tab?.tree_root && this.tree.family(this.tree.root(tab.tree_root)).includes(state.selected)
        ? this.tree.root(tab.tree_root) : null;
      this.root = tabRoot || selectedRoot;
      const hasAgents = this.hasAgents(this.root);
      if (canRenderBreadcrumb && typeof AgentTree.renderBreadcrumb === "function") {
        AgentTree.renderBreadcrumb({
          document,
          container: breadcrumbHost,
          tree: this.tree,
          rootId: this.root,
          selectedId: state.selected,
          onSelect: id => action(() => select(id, {tabId: state.threadTabs?.selected, focus: false})),
        });
      }
      if (tab?.tree_root && (!hasAgents || this.root !== tab.tree_root))
        state.threadTabs.setTree(hasAgents ? this.root : null, hasAgents && tab.tree_open);
      if (this.root && this.tree.nodes.has(this.root)) {
        panel.update([...this.tree.nodes.values()], this.root, state.selected, {
          closedCount: familyClosedCount,
          partialClosed: familyPartialClosed,
        });
      }
      $("panel-agents").hidden = !hasAgents;
      $("panel-context").hidden = !hasAgents;
      $("context-info").setAttribute("role", hasAgents ? "tabpanel" : "region");
      $("conversation").classList.toggle("has-agent-tree", hasAgents);
      if (!hasAgents && [$("panel-agents"), $("panel-context")].includes(document.activeElement))
        $(state.mobileChat?.matches ? "mobile-sheet-back" : "toggle-context").focus();
      if (!hasAgents && this.mode === "agents") {
        this.setMode("context", false);
      }
      this.applyDefault();
    },
    childCount(id) { return this.tree.openDescendants(id).length; },
    familyLabel(id) { return threadGrouping.familyLabel(this.tree.openDescendants(id).map(child => this.tree.nodes.get(child))); },
    recipient() {
      const tab = currentTab();
      if (!tab?.tree_root && !this.hasAgents(this.root)) return "";
      return (state.detail?.work_thread?.thread_id === state.selected ? state.detail.work_thread.title : this.tree.nodes.get(state.selected)?.title) || "selected agent";
    },
    bind({preservePanel = false, dock = false} = {}) {
      if (!preservePanel) { familyThreads = []; familyClosedCount = 0; familyPartialClosed = false; }
      const draft = !state.selected || isSessionDraft() || state.selected === "new-session";
      defaultPending = !preservePanel && !dock && !state.paneMode && !draft;
      if (!preservePanel || draft) {
        if (typeof readSavedContextCollapsed === "function") contextCollapsed = readSavedContextCollapsed();
        this.setMode("context", false);
      } else layoutContext();
      this.update();
      // Composite /open delivers agent_tree inline; older backends load it separately.
      if (!dock && !state.paneMode && !draft && !state.config?.compositeOpen) this.load().catch(showError);
    },
    applyDefault() {
      if (!defaultPending || !state.selected || isSessionDraft() || !this.hasAgents(this.root)) return;
      defaultPending = false;
      // Keep the inline header breadcrumb primary: prepare Agents as the side panel's
      // active tab when collapsed without auto-expanding the 52% tree over the conversation.
      state.threadTabs?.setTree(this.root, false);
      if ($("context-panel").hidden) this.setMode("agents", false);
      renderStatus();
    },
    cancelDefault() { defaultPending = false; },
    setMode(mode, remember = true) {
      if (mode === "agents" && !this.hasAgents(this.root)) mode = "context";
      if (remember) this.cancelDefault();
      this.mode = mode;
      if (mode !== "agents") panel.clearMessages();
      $("agent-tree-panel").hidden = mode !== "agents"; $("context-info").hidden = mode === "agents";
      $("context-panel").classList.toggle("agents-mode", mode === "agents");
      $("context-panel").setAttribute("aria-label", mode === "agents" ? "Agent tree" : "Thread context");
      for (const key of ["agents", "context"]) {
        $("panel-" + key).setAttribute("aria-selected", String(mode === key));
        $("panel-" + key).tabIndex = mode === key ? 0 : -1;
      }
      syncGrip?.();
      if (remember) state.threadTabs?.setTree(this.hasAgents(this.root) ? this.root : null, mode === "agents");
      layoutContext();
    },
    async open(id = state.selected) {
      if (!id || id === "new-session") return;
      if (state.paneMode) { await window.parent.agentCoordOpenTree(id); return; }
      if (globalThis.agentCoordPanes?.active) globalThis.agentCoordPanes.leave();
      if (state.selected !== id || !currentTab()) await select(id);
      if (state.selected !== id) return;
      this.update();
      this.root = currentTab()?.tree_root || this.tree.root(id);
      if (this.hasAgents(this.root)) {
        state.threadTabs?.setTree(this.root, true);
        this.setMode("agents");
        setContextCollapsed(false, {persist: false});
        if (state.mobileChat?.matches) state.mobileChat.open("context");
        if (panel.view?.fitted) panel.fit(state.mobileChat?.matches || panel.view.fullFit);
        renderStatus();
      }
      try { await this.load(); }
      catch (error) {
        panel.empty.textContent = "Could not load the full tree. Open Agents again to retry.";
        if (!panel.tree?.nodes.size) panel.empty.hidden = false;
        throw error;
      }
      if (state.selected === id && this.hasAgents(this.root)) {
        state.threadTabs?.setTree(this.root, true);
        if (this.mode !== "agents") {
          this.setMode("agents");
          setContextCollapsed(false, {persist: false});
          if (state.mobileChat?.matches) state.mobileChat.open("context");
          renderStatus();
        }
        this.update();
        if (panel.view?.fitted) panel.fit(state.mobileChat?.matches || panel.view.fullFit);
      }
    },
  };
  const panel = new AgentTree.Panel({document, window, host: $("agent-tree-panel"), providerLogo: globalThis.providerLogo,
    onLoadClosed: () => controller.load().catch(showError),
    onSelect: id => action(async () => {
      if (id === state.selected) return;
      const tabId = state.threadTabs?.selected;
      // Use the ordinary conversation path so all state remains thread-local.
      await select(id, {tabId, focus: false});
    })});
  window.agentCoordOpenTree = id => controller.open(id);
  $("panel-agents").onclick = () => action(() => controller.open());
  $("panel-context").onclick = () => controller.setMode("context");
  $("close-context-panel").onclick = () => {
    controller.cancelDefault();
    if (state.mobileChat?.matches) state.mobileChat.close();
    else setContextCollapsed(true);
  };
  for (const key of ["agents", "context"]) $("panel-" + key).onkeydown = event => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const next = event.key === "Home" ? "agents" : event.key === "End" ? "context" : key === "agents" ? "context" : "agents";
    if ($("panel-" + next).hidden) return;
    $("panel-" + next).focus(); $("panel-" + next).click();
  };
  const grip = $("agent-panel-resize");
  const defaultContextWidth = parseFloat(globalThis.getComputedStyle?.(document.documentElement)?.getPropertyValue("--chat-reference-width")) || 340;
  let resizing = false, width = 52, contextWidth = defaultContextWidth;
  try { width = Number(localStorage.getItem("agent-coord.agent-panel-width")) || 52; } catch { /* Optional preference. */ }
  try { contextWidth = Number(localStorage.getItem("agent-coord.context-panel-width")) || defaultContextWidth; } catch { /* Optional preference. */ }
  var syncGrip = () => {
    const agents = controller.mode === "agents";
    grip.setAttribute("aria-label", agents ? "Resize agent tree panel" : "Resize thread context panel");
    grip.setAttribute("aria-valuemin", agents ? "30" : "220");
    grip.setAttribute("aria-valuemax", agents ? "70" : "560");
    grip.setAttribute("aria-valuenow", String(Math.round(agents ? width : contextWidth)));
  };
  const resize = value => {
    if (controller.mode === "agents") {
      width = Math.max(30, Math.min(70, value));
      $("conversation").style.setProperty("--agent-panel-width", width + "%");
    } else {
      contextWidth = Math.max(220, Math.min(560, Math.round(value)));
      $("conversation").style.setProperty("--context-panel-width", contextWidth + "px");
    }
    syncGrip();
  };
  $("conversation").style.setProperty("--agent-panel-width", Math.max(30, Math.min(70, width)) + "%");
  $("conversation").style.setProperty("--context-panel-width", Math.max(220, Math.min(560, Math.round(contextWidth))) + "px");
  syncGrip();
  const saveWidth = () => {
    try {
      if (controller.mode === "agents") localStorage.setItem("agent-coord.agent-panel-width", width);
      else localStorage.setItem("agent-coord.context-panel-width", contextWidth);
    } catch { /* Optional preference. */ }
  };
  grip.onpointerdown = event => { resizing = true; grip.setPointerCapture(event.pointerId); event.preventDefault(); };
  grip.onpointermove = event => {
    if (!resizing) return;
    const rect = $("conversation").getBoundingClientRect();
    const px = rect.right - event.clientX;
    resize(controller.mode === "agents" ? px / rect.width * 100 : Math.min(px, Math.max(220, rect.width - 300)));
  };
  grip.onpointerup = grip.onpointercancel = () => { resizing = false; saveWidth(); };
  grip.onkeydown = event => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    if (controller.mode === "agents") resize(event.key === "Home" ? 30 : event.key === "End" ? 70 : width + (event.key === "ArrowLeft" ? 5 : -5));
    else resize(event.key === "Home" ? 220 : event.key === "End" ? 560 : contextWidth + (event.key === "ArrowLeft" ? 24 : -24));
    saveWidth();
  };
}
let contextCollapsed = null;
function readSavedContextCollapsed() {
  try {
    const saved = localStorage.getItem("agent-coord.context-collapsed");
    if (saved === "true" || saved === "false") return saved === "true";
  } catch { /* The panel remains usable without preference storage. */ }
  return null;
}
contextCollapsed = readSavedContextCollapsed();
function layoutContext() {
  if (state.mobileChat?.matches) { state.mobileChat.layoutContext(); return; }
  const panel = $("context-panel"), button = $("toggle-context");
  const draft = isSessionDraft() || state.selected === "new-session" || $("conversation").classList.contains("session-draft");
  const expanded = document.body.classList.contains("chat-expanded");
  // Expansion temporarily hides context without changing the saved panel preference.
  const collapsed = Boolean(state.asks?.thread.docked) || expanded || draft || (contextCollapsed ?? compactContext.matches);
  const containsFocus = panel.contains(document.activeElement);
  panel.hidden = collapsed;
  $("conversation").classList.toggle("context-collapsed", collapsed);
  $("conversation").classList.toggle("agents-visible", !collapsed && state.agentTreeController?.mode === "agents");
  const label = (collapsed ? "Show " : "Hide ") + (state.agentTreeController?.mode === "agents" ? "agent tree" : "thread context");
  button.setAttribute("aria-expanded", String(!collapsed));
  button.setAttribute("aria-label", label);
  button.title = label;
  if (collapsed && containsFocus) $(expanded ? "expand-chat" : "toggle-context").focus({preventScroll: true});
}
function setContextCollapsed(collapsed, {persist = true} = {}) {
  if (!collapsed) state.asks?.thread.close({restoreFocus: false});
  state.agentTreeController?.cancelDefault();
  contextCollapsed = collapsed;
  if (persist) {
    try { localStorage.setItem("agent-coord.context-collapsed", String(collapsed)); } catch { /* Preferences are optional. */ }
  }
  layoutContext();
}
$("toggle-context").onclick = () => setContextCollapsed(!$("context-panel").hidden);
compactContext.addEventListener("change", layoutContext);
layoutContext();
if (typeof AgentTree !== "undefined") setupAgentTree();
state.scratchpad = new ThreadScratchpad({panel: $("thread-scratchpad"), input: $("scratchpad-text"), status: $("scratchpad-status"), api, compactStatus: true});
state.outgoing = new OutgoingMessages({itemText});
if (!state.paneMode) {
  state.projectScratchpad = new ProjectScratchpad({document, view: window, api});
  window.agentCoordProjectScratchpad = state.projectScratchpad;
}
ProjectScratchpad.bindShortcut(document, () => state.paneMode ? window.parent.agentCoordProjectScratchpad : state.projectScratchpad);
if (typeof SendWorkPalette !== "undefined") {
  if (!state.paneMode) window.agentCoordSendWork = new SendWorkPalette({document, view: window, api,
    workspace: () => state.config && state.folders?.selected?.cwd,
    threads: () => state.viewThreads || state.sessions, storage: sessionStorage,
    openThread: id => select(id).catch(showError)});
  SendWorkPalette.bindShortcut(document, () => state.paneMode ? window.parent.agentCoordSendWork : window.agentCoordSendWork);
}
state.mobileChat = new MobileChat({getThread: () => state.detail?.work_thread, onBack: goHome, onLayout: () => state.timelineScroll?.layout(), onContextLayout: layoutContext});
window.agentCoordFindThreads = () => { goHome({restoreDispatcher: false}); $("search").focus(); $("search").select(); };
document.addEventListener("keydown", event => {
  if (event.defaultPrevented || document.querySelector("dialog[open]")) return;
  if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "f" &&
      (state.dispatchWorkspace?.active || state.paneMode && window.parent.document.body.classList.contains("dispatcher-workspace"))) {
    event.preventDefault();
    (state.paneMode ? window.parent : window).agentCoordFindThreads(); return;
  }
  if (event.key === "Escape" && document.querySelector("#composer-tools:popover-open")) return;
  if (event.key === "Escape" && document.body.classList.contains("chat-expanded")) {
    event.preventDefault(); setChatExpanded(false); $("expand-chat").focus(); return;
  }
  if (document.body.classList.contains("navigation-open")) {
    if (event.key === "Escape") { event.preventDefault(); setNavigation(false); $("menu-toggle").focus(); }
    if (event.key === "Tab") {
      const items = [...$("sidebar").querySelectorAll("a, button:not(:disabled), select, summary")].filter(item => item.getClientRects().length);
      const first = items[0], last = items[items.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
    return;
  }
  if (event.key === "/" && !event.metaKey && !event.ctrlKey && !event.altKey && !event.target.closest("input, textarea, select, [contenteditable]")) {
    event.preventDefault(); goHome(); $("search").focus();
  }
});
$("search").onkeydown = event => {
  if (event.key === "Escape") { $("search").value = ""; filtersChanged(); }
};
async function sendMessage(mode = "send", {quiet = false} = {}) {
  const reviewing = state.detail?.reviews?.some(run => run.active);
  const knownThread = state.detail?.work_thread || state.sessions?.find(s => s.thread_id === state.selected);
  const activeClient = knownThread?.client;
  if (reviewing) mode = "steer";
  else if (state.detail?.running && ["antigravity", "kimi"].includes(activeClient) && !knownThread?.can_steer) mode = "queue";
  const detail = state.detail;
  const dispatcher = !!knownThread?.dispatcher;
  const id = state.selected, text = $("message").value;
  const input = $("message"), doc = input.ownerDocument;
  const hadComposerFocus = doc?.activeElement === input;
  const navigationRevision = state.navigationRevision;
  const draft = isSessionDraft() ? state.newSessionDraft : null, sendKey = draft || id;
  const draftId = draft?.draftId || id;
  const ticket = state.rollUp?.ticket(id);
  const images = state.attachments?.snapshot(draftId) || [];
  // A runtime command that changes the conversation never steers a turn:
  // during one, the server queues it to run when the turn ends. This mirrors
  // turn_bound_command in codex_app_server.py; reports run at once.
  const commandParts = text.trim().split(/\s+/), commandName = commandParts[0].toLowerCase();
  const turnBoundCommand = ["/compact", "/yolo"].includes(commandName) ||
    (["/fast", "/ultrafast", "/utrafast"].includes(commandName) && (commandParts.length === 1 || commandParts[1].toLowerCase() !== "status")) ||
    (["/cd", "/model", "/effort", "/permissions"].includes(commandName) && commandParts.length > 1);
  if (/^\s*\/compact(?:\s|$)/i.test(text)) {
    if (images.length) throw new Error("Remove attached images before using /compact.");
    if (draft || (detail?.thread?.turns?.length === 0 && !knownThread?.turn_id))
      throw new Error("Send a message before compacting this conversation.");
    if (detail?.session?.supports_compaction === false) throw new Error("This provider does not offer /compact.");
  }
  const orderedInput = mode === "send" && !dispatcher && !reviewing && !text.trimStart().startsWith("/") &&
    state.outgoing?.pendingTransferCounts?.has(id) && ["codex", "claude"].includes(activeClient);
  const ordinaryStartingInput = mode === "send" && (orderedInput || detail?.acceptsUntargetedInput) &&
    ["codex", "claude"].includes(activeClient) && !text.trimStart().startsWith("/");
  const browserSession = Boolean(detail?.work_thread ? detail.work_thread.browser_session : knownThread?.browser_session);
  const archived = (detail?.work_thread?.attention || knownThread?.attention) === "archived";
  const isBusy = typeof sessionBusy === "function" ? sessionBusy(id)
    : Boolean(state.busy || state.modelSaving?.has(sendKey) || state.transferLocks?.has(id) || state.sending?.has(sendKey));
  const saveDraftValue = (targetId, value) => {
    if (typeof persistentConversationCache !== "undefined") persistentConversationCache.saveDraft(targetId, value);
    else if (value) state.drafts.set(targetId, value);
    else state.drafts.delete(targetId);
  };
  if (isBusy || !browserSession || archived || state.closing?.has(state.selected) ||
      (!dispatcher && !reviewing && detail?.running && !detail.activeTurn && !ordinaryStartingInput && !turnBoundCommand) || state.attachments?.pending(draftId) || (!text.trim() && !images.length)) return;
  const sendQuietly = Boolean(quiet || state.quietNext);
  if (state.quietNext) { state.quietNext = false; $("composer-quiet")?.setAttribute?.("aria-pressed", "false"); }
  const mentions = state.mentions?.snapshot(draftId, text) || [];
  const body = {message: text};
  if (state.failureContinuation?.threadId === id) body.continueAfterTurnId = state.failureContinuation.turnId;
  if (sendQuietly) body.quiet = true;
  if (mentions.length) body.mentions = mentions;
  if (state.sourceWindowId) body.windowId = state.sourceWindowId;
  if (images.length) body.images = images.map(({name, url}) => ({name, url}));
  if (!dispatcher && !reviewing && !orderedInput && !turnBoundCommand && detail?.running && detail.activeTurn && mode !== "queue") body.expectedTurnId = detail.activeTurn;
  (state.sending ||= new Set()).add(sendKey); renderStatus();
  let echo = null;
  const showOutgoing = () => {
    if (id === state.selected && (state.timelineThread === id || (!state.detail && typeof $("timeline")?.querySelectorAll === "function"))) {
      if (state.timelineThread !== id && !state.detail) $("timeline").querySelector?.(":scope > p.empty")?.remove();
      state.outgoing.update(document, $("timeline"), id, state.detail);
    }
  };
  let dispatchReceived = false;
  let commandCompleted = false;
  try {
    const command = text.trim().split(/\s+/)[0].toLowerCase();
    if (command === "/fork" || command === "/close") {
      if (text.trim().toLowerCase() !== command) throw new Error("Use " + command + " without arguments.");
      if (images.length) throw new Error("Remove attached images before using " + command + ".");
    }
    if (isSessionDraft()) {
      if (command === "/fork") throw new Error("Send a message before forking this conversation.");
      if (command === "/close") {
        saveDraftValue("new-session", ""); state.attachments?.drafts.delete(draftId); state.mentions?.drafts.delete(draftId);
        $("message").value = ""; state.newSessionDraft = null; goHome(); return;
      }
      await sendSessionDraft(text, images, mentions, {quiet: sendQuietly}); return;
    }
    if (command === "/fork" || command === "/close") {
      const clearCommand = () => {
        state.commandFeedback.delete(id);
        if (id === state.selected && $("message").value === text) {
          $("message").value = ""; saveDraftValue(id, "");
        } else if (state.drafts.get(id) === text) saveDraftValue(id, "");
      };
      // Thread actions run immediately, including when the composer is in queue mode.
      if (command === "/fork") await forkThread(clearCommand);
      else await toggleThreadClosed(detail?.work_thread || knownThread, clearCommand);
      return;
    }
    if (dispatcher && !text.trim().startsWith("/")) {
      body.askDispatcher = !!$("dispatch-direct")?.checked;
      body.requestId = DispatchUI.requestKey(sessionStorage, id, body);
    }
    if (command !== "/compact" && !reviewing && !detail?.running && mode !== "queue" && !body.continueAfterTurnId) state.reviewUI?.decorate(body, id);
    body.requestId ||= DispatchUI.requestKey(sessionStorage, id, body);
    // Queued, reviewed, and command input have their own displays.
    echo = !text.trim().startsWith("/") && body.review == null && (dispatcher || mode !== "queue")
      ? state.outgoing?.add(id, {text, images: images.length, requestId: dispatcher ? body.requestId : null,
        submissionId: body.requestId, detail: conversationEntry(id).detail || detail}) : null;
    if (echo) {
      if (!detail && !conversationEntry(id).detail) echo.needsHistoryBaseline = true;
      if (id === state.selected && $("message").value === text) { $("message").value = ""; saveDraftValue(id, ""); }
      showOutgoing();
      if (id === state.selected) state.timelineScroll?.latest();
    }
    if (!detail && conversationEntry(id).pending) {
      await conversationEntry(id).pending.catch(() => {});
      const hydrated = conversationEntry(id).detail;
      if (!dispatcher && !reviewing && !orderedInput && !turnBoundCommand && hydrated?.running && hydrated.activeTurn && mode !== "queue" && !body.expectedTurnId) {
        body.expectedTurnId = hydrated.activeTurn;
      }
    }
    let result;
    try {
      result = await api(sessionPath(id) + (!dispatcher && mode === "queue" ? "/queue" : "/messages"), body);
    } catch (error) {
      // The authenticated stream can confirm durable intake before an HTTP response is lost.
      if (echo?.acceptance) result = {acceptedMessage: echo.acceptance};
      else if (echo?.transferReceipt) result = {transferSubmission: echo.transferReceipt};
      else throw error;
    }
    if (result.transferSubmission) {
      const receipt = result.transferSubmission;
      if (receipt.threadId !== id || receipt.requestId !== body.requestId || !["queued", "uncertain", "committed", "failed"].includes(receipt.state))
        throw new Error("Message receipt could not be confirmed.");
      state.outgoing.transfers(id, [receipt], conversationEntry(id).detail || detail);
      showOutgoing();
    } else if (echo && result.queued) {
      state.outgoing.withdraw(id, echo); showOutgoing();
    } else if (echo) {
      if (result.acceptedMessage) state.outgoing.confirm(id, [result.acceptedMessage]);
      state.outgoing.accepted(echo); showOutgoing();
    }
    sessionStorage.removeItem("dispatch-request:" + id);
    if (body.continueAfterTurnId && state.failureContinuation?.threadId === id
        && state.failureContinuation.turnId === body.continueAfterTurnId) state.failureContinuation = null;
    state.reviewUI?.sent(id);
    dispatchReceived = !!result.dispatched;
    commandCompleted = !!result.command;
    if (result.dispatched) {
      sessionStorage.removeItem("dispatch-request:" + id);
      if (body.askDispatcher && state.dispatchDock?.active === id) state.dispatchDock.expand(true);
      if ($("dispatch-direct")) $("dispatch-direct").checked = false;
    }
    state.attachments?.sent(id, images);
    state.mentions?.sent(id, text, mentions);
    if (result.command) state.commandFeedback.set(id, result.command.message);
    else if (result.queuedReason === "compaction") state.commandFeedback.set(id, "Queued. It sends when compaction finishes.");
    else if (result.queuedReason === "turn") state.commandFeedback.set(id, "Queued. " + command + " runs when this turn finishes.");
    else state.commandFeedback.delete(id);
    // A settings command returns the saved session; show it at once, as the pickers do.
    if (result.command && result.session?.thread_id === id && state.selected === id && state.detail?.session) state.detail.session = result.session;
    if (echo) { /* The composer was cleared on Enter; keep anything typed since. */ }
    else if (id === state.selected) {
      if ($("message").value === text) { $("message").value = ""; saveDraftValue(id, ""); }
      else saveDraftValue(id, $("message").value);
    } else if (state.drafts.get(id) === text) saveDraftValue(id, "");
    if (result.transferSubmission && result.transferSubmission.state !== "committed") return;
    // Acceptance releases the composer. Neither transcript reconciliation nor
    // an unrelated inventory read is part of sending the user's message.
    const refreshFailed = error => showError(new Error("Your message was received, but the view could not refresh. " + error.message));
    const refreshing = id === state.selected ? refreshDetail({background: true}) : Promise.resolve();
    refreshing.then(() => {
      if (!result.command) return state.rollUp?.responded(ticket, {pending: !!state.detail?.requests?.length});
    }).catch(refreshFailed);
    refreshList({background: true}).catch(refreshFailed);
  }
  catch (error) {
    if (dispatchReceived) {
      console.warn("Dispatcher accepted request before UI refresh failed", error);
      throw new Error("Your request was received, but the view could not refresh. Do not send it again.");
    }
    if (echo?.status === "sending" && (error.code === "submission_uncertain" ||
        /unconfirmed outcome|receipt could not be saved|Could not confirm whether the message was accepted/.test(error.message || "") ||
        error.status == null || error.status >= 500)) {
      echo.status = "uncertain";
      showOutgoing();
      reconcileUncertainDelivery(id);
    } else if (echo?.status === "sending") {
      // Not accepted: say so where the message appeared and return the text.
      state.outgoing.rejected(echo, error.message || String(error));
      if (id === state.selected) { if (!$("message").value.trim()) $("message").value = text; }
      else if (!state.drafts.get(id)) saveDraftValue(id, text);
      showOutgoing();
    }
    throw error;
  }
  finally {
    state.sending.delete(sendKey); renderStatus();
    // Local commands leave the composer ready for the next message. Restore
    // focus only if refresh lost it, without overriding navigation or a click.
    if (commandCompleted && hadComposerFocus && state.selected === id && state.navigationRevision === navigationRevision &&
        !$("composer").hidden && !input.disabled && doc.hasFocus() && !doc.querySelector("dialog[open]") &&
        [input, doc.body, doc.documentElement].includes(doc.activeElement)) input.focus({preventScroll: true});
    if (state.paneMode) globalThis.agentCoordPane?.saveDraft();
  }
}
// A send whose response was lost (a suspended page, a dropped mobile link)
// may still have been accepted. Read the conversation again on a bounded
// schedule: its acceptance receipt or the provider's copy of the message then
// settles the unconfirmed echo without the user sending it twice.
const UNCERTAIN_DELIVERY_READS = [2000, 5000, 10000, 20000, 40000, 60000];
function reconcileUncertainDelivery(id, attempt = 0) {
  const entry = state.conversations?.get(id);
  if (!entry) return;
  clearTimeout(entry.deliveryTimer);
  entry.deliveryTimer = null;
  const unresolved = () => state.outgoing?.list(id).some(echo => echo.status === "uncertain");
  if (attempt >= UNCERTAIN_DELIVERY_READS.length || !unresolved()) return;
  entry.deliveryTimer = setTimeout(async () => {
    entry.deliveryTimer = null;
    // A hidden page reads again when it returns; another conversation settles on its next open.
    if (!document.hidden && id === state.selected && state.conversations?.get(id) === entry) {
      await refreshDetail({background: true}).catch(() => {});
      if (id === state.selected && state.timelineThread === id) state.outgoing.update(document, $("timeline"), id, state.detail);
    }
    reconcileUncertainDelivery(id, attempt + 1);
  }, UNCERTAIN_DELIVERY_READS[attempt]);
}
$("composer").onsubmit = event => { event.preventDefault(); action(sendMessage); };
if ($("composer-quiet")) {
  $("composer-quiet").onclick = () => {
    state.quietNext = !state.quietNext;
    renderStatus();
  };
}
$("message").addEventListener("focus", renderStatus);
$("message").addEventListener("blur", renderStatus);
async function toggleDispatcher(thread = state.detail?.work_thread) {
  if (!thread) return;
  await api(sessionPath(thread.thread_id) + "/dispatch", {enabled: !thread.dispatcher});
  if (!thread.dispatcher) state.dispatchDock?.remember(thread.project_cwd || thread.cwd, {id: thread.thread_id, hidden: false});
  if (state.selected === thread.thread_id) await refreshDetail();
  await refreshList();
}
function composerKeydown(event) {
  if (event.isComposing || event.keyCode === 229 || state.slashCommands?.composing) return;
  if ((event.metaKey || event.ctrlKey) && event.altKey && !event.shiftKey && event.key === "Enter") {
    event.preventDefault();
    if (!$("send").disabled) action(() => sendMessage("send", {quiet: true}));
    return;
  }
  if (event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return;
  if (state.slashCommands?.keydown(event)) return;
  if (state.mentions?.keydown(event)) return;
  if (event.key === "Enter") {
    if (globalThis.matchMedia?.("(hover: none) and (pointer: coarse)").matches) return;
    event.preventDefault();
    if (!$("send").disabled) $("composer").requestSubmit();
  } else if (event.key === "Tab" && state.detail?.running && ($("message").value.trim() || state.attachments?.snapshot().length)) {
    event.preventDefault();
    if (!$("queue").disabled) action(() => sendMessage("queue"));
  }
}
$("message").onkeydown = composerKeydown;
// An idle conversation's provider process may have been released, and
// starting it again (Antigravity's agy acp, Claude Code) can take many seconds.
// Opening a conversation keeps it offline, including its programmatic composer
// focus; tapping into or typing in the composer starts it, so sending need not
// wait. At most once in five minutes per conversation.
const PREWARM_INTERVAL = 300000, prewarmedAt = new Map();
function prewarmConversation({typed = false} = {}) {
  const work = state.detail?.work_thread, id = state.selected;
  if (!work?.browser_session || state.detail.running || isSessionDraft() || work.attention === "archived") return;
  if (typed && !$("message").value.trim()) return;
  if (Date.now() - (prewarmedAt.get(id) || 0) < PREWARM_INTERVAL) return;
  prewarmedAt.set(id, Date.now());
  api(sessionPath(id) + "/prewarm", {}).catch(() => {});
}
$("message").addEventListener("input", () => prewarmConversation({typed: true}));
$("message").addEventListener("pointerdown", () => prewarmConversation());
$("queue").onclick = () => action(() => sendMessage("queue"));
$("stop").onclick = () => action(async () => { await api(sessionPath(state.selected) + "/interrupt", {}); }, $("stop"));
async function toggleCloseWhenDone(id = state.selected) {
  if (!id || !state.detail || state.closeWhenDoneSaving?.has(id)) return;
  state.closeWhenDoneSaving ||= new Set(); state.closeWhenDoneSaving.add(id);
  const request = state.detail.close_when_done;
  const enabled = !(request?.success_only && ["queued", "closing"].includes(request.status));
  renderStatus();
  try {
    const result = await api(threadPath(id) + "/close-when-done", {enabled});
    const entry = state.conversations?.get(id);
    if (entry) entry.revision++;
    if (id === state.selected && state.detail) state.detail.close_when_done = result;
  } finally { state.closeWhenDoneSaving.delete(id); renderStatus(); }
}
async function threadClosedWhenDone(id) {
  // The host handles the shared tab strip for pane documents.
  if (state.paneMode) return;
  const thread = await api(threadPath(id));
  if (thread.attention !== "archived") return;
  state.sessions = state.sessions.filter(item => item.thread_id !== id);
  state.viewThreads = state.viewThreads?.filter(item => item.thread_id !== id);
  state.threadActions?.notify("close:" + id, "Thread closed after successful completion");
  await state.threadTabs?.close(id, {force: true});
  if (state.selected === id) goHome();
  renderList();
  refreshList().catch(showError);
}
$("close-when-done").onclick = () => action(onHeaderThread(thread => toggleCloseWhenDone(thread.thread_id)));
async function toggleThreadClosed(thread = state.detail?.work_thread, onSuccess = () => {}, options = {}) {
  const resolveTarget = options?.resolveTarget;
  if (resolveTarget) {
    const live = resolveTarget();
    if (!live) return;
    thread = live;
  }
  const id = thread?.thread_id || state.selected;
  if (!id || !thread || state.closing.has(id) || state.confirmingCloses?.has(id)) return;
  const reopening = thread.attention === "archived";
  let closeOptions = {body: {}, subagents: []};
  if (!reopening && state.threadActions?.prepareClose) {
    state.confirmingCloses ||= new Set(); state.confirmingCloses.add(id);
    try { closeOptions = await state.threadActions.prepareClose(id, api); }
    finally { state.confirmingCloses.delete(id); }
    if (!closeOptions) return;
  }
  if (resolveTarget) {
    const live = resolveTarget();
    if (!live) return;
    thread = live;
  }
  const previous = {...thread, thread_id: id};
  const snapshot = reopening ? null : state.threadActions?.captureClose(id);
  // Hide closing cards immediately, but keep their records for rollback. Polls
  // may still return the open thread while the provider finishes stopping it.
  state.pendingCloses ||= new Set();
  if (!reopening) state.pendingCloses.add(id);
  ++listRequest;
  state.closing.add(id); renderStatus();
  renderList();
  try {
    const result = await api(threadPath(id) + (reopening ? "/reopen" : "/close"), closeOptions.body);
    ++listRequest;
    if (!reopening && result?.closed_thread_ids) {
      const closedIds = new Set(result.closed_thread_ids);
      state.sessions = state.sessions.filter(item => !closedIds.has(item.thread_id));
      state.viewThreads = state.viewThreads?.filter(item => !closedIds.has(item.thread_id));
      // Remove stopped child tabs too, without navigating away from the parent.
      for (const child of result.closed_thread_ids.filter(child => child !== id)) {
        await state.threadTabs?.close(child, {force: true});
      }
      if (result.subagent_close_errors?.length) {
        refreshList().catch(showError);
        const errors = result.subagent_close_errors.map(item => {
          const child = closeOptions.subagents.find(child => child.thread_id === item.thread_id);
          return (child?.title || item.thread_id) + ": " + item.error;
        });
        throw new Error(`${closedIds.size} subagent thread${closedIds.size === 1 ? "" : "s"} closed. Parent kept open. ` + errors.join(" "));
      }
    }
    onSuccess();
    if (!reopening) {
      state.sessions = state.sessions.filter(item => item.thread_id !== id);
      state.viewThreads = state.viewThreads?.filter(item => item.thread_id !== id);
      const restored = new Set();
      const notice = result?.close_notice || (closeOptions.subagents.length
        ? `Thread and ${closeOptions.subagents.length} subagent thread${closeOptions.subagents.length === 1 ? "" : "s"} closed`
        : "Thread closed · " + (thread.title || "Available in Closed"));
      state.threadActions?.notify("close:" + id, notice, async () => {
        if (state.closing.has(id)) throw new Error("Wait for the thread to finish closing.");
        state.closing.add(id);
        try {
          // Do not undo a later decision made in another tab or conversation.
          for (const saved of [previous, ...closeOptions.subagents]) {
            const current = await api(threadPath(saved.thread_id));
            if (current.attention !== "archived" && !restored.has(saved.thread_id)) continue;
            await api(threadPath(saved.thread_id) + "/reopen", {});
            restored.add(saved.thread_id);
            if (saved.attention === "later") {
              const body = saved.snoozed_until > Date.now() / 1000
                ? {snoozed_until: saved.snoozed_until} : {attention: "later"};
              await api(threadPath(saved.thread_id), body);
            }
          }
          // Reopening restores visibility only; never submit or resume work.
          await refreshList();
          if (state.selected === id) await refreshDetail();
        } finally { state.closing.delete(id); renderStatus(); renderList(); }
      });
      state.threadActions?.closed(snapshot);
      if (state.selected === id) $("view").value = "active";
      // A confirmed thread close also removes its tab. /close is still busy
      // sending here, so bypass the guard for this completed lifecycle action.
      await state.threadTabs?.close(id, {force: true});
    }
    if (state.selected === id) {
      $("view").value = "active";
      if (reopening) await refreshDetail();
      else goHome();
    }
  } finally {
    ++listRequest;
    state.pendingCloses.delete(id);
    state.closing.delete(id); renderStatus(); renderList();
  }
  // The close response is authoritative. A slow inventory refresh must not
  // delay local feedback or keep the action busy after shutdown succeeds.
  refreshList().catch(showError);
}
$("close-thread").onclick = () => action(onHeaderThread(thread => toggleThreadClosed(thread)), $("close-thread"));
$("park").onclick = () => action(onHeaderThread(toggleThreadLater), $("park"));
$("snooze-thread-button").onclick = () => onHeaderThread(openThreadSnooze)();
$("resume-snooze").onclick = () => action(onHeaderThread(resumeThreadSnooze), $("resume-snooze"));
$("snooze-duration").onchange = () => {
  const custom = $("snooze-duration").value === "custom";
  $("snooze-custom-label").hidden = !custom; $("snooze-custom").required = custom;
  $("snooze-policy").textContent = $("snooze-duration").value === "none"
    ? "New results can appear in Attention. The thread stays in Later and the agent can keep working."
    : "Bring back to Attention at this time. Notifications stay quiet until then; the agent can keep working.";
  if (custom) $("snooze-custom").focus();
};
$("snooze-form").onsubmit = async event => {
  event.preventDefault();
  if ($("save-snooze").disabled) return;
  $("save-snooze").disabled = true; $("snooze-error").hidden = true;
  const revision = state.snoozeDialogRevision;
  try {
    const thread = state.snoozingThread, choice = $("snooze-duration").value;
    const deadline = choice === "none" ? null : snoozeTime(choice, $("snooze-custom").value);
    $("snooze-dialog").close();
    if (deadline === null) {
      const ticket = state.rollUp?.ticket(thread.thread_id);
      if (await updateThreadAttention(thread, {attention: "later"}) !== false) await state.rollUp?.responded(ticket);
    } else await snoozeThread(thread, deadline);
  } catch (error) {
    if (revision !== state.snoozeDialogRevision) { showError(error); return; }
    $("snooze-error").textContent = error.message + " Try again."; $("snooze-error").hidden = false;
    if (!$("snooze-dialog").open) $("snooze-dialog").showModal();
  }
  finally { if (revision === state.snoozeDialogRevision) $("save-snooze").disabled = false; }
};
$("handle-response").onclick = () => action(onHeaderThread(markThreadHandled), $("handle-response"));
$("session-name").onclick = startTitleEdit;
$("rename-thread").onclick = onHeaderThread(startTitleEdit);
$("rename-name").oninput = () => {
  $("rename-name").setCustomValidity("");
  if (state.titleEdit) {
    state.titleEdit.error = "";
    (state.titleDrafts ||= new Map()).set(state.titleEdit.id, {value: $("rename-name").value});
    renderTitle();
  }
};
$("rename-name").onblur = () => saveTitleEdit({focus: false}).catch(showError);
$("rename-name").onkeydown = event => {
  if (event.key === "Escape") { event.preventDefault(); cancelTitleEdit(); }
  if (event.key === "Enter" && event.isComposing) event.preventDefault();
};
$("rename-form").onsubmit = event => { event.preventDefault(); action(saveTitleEdit); };
$("edit-permissions").onclick = openSessionPermissions;
$("status-group").onclick = () => action(() => organizeThread(state.detail?.work_thread), $("status-group"));
document.querySelectorAll("[data-close]").forEach(button => { button.onclick = () => $(button.dataset.close).close(); });
guardContextPress($("context-info"));
$("edit-checkpoint").onclick = () => {
  const work = state.detail.work_thread, cp = work.checkpoint;
  const domain = $("checkpoint-domain");
  domain.value = work.domain || ""; domain.dataset.original = domain.value;
  delete domain.dataset.reset; delete domain.dataset.edited;
  const counts = new Map();
  for (const thread of state.viewThreads || []) {
    if (thread.cwd === work.cwd && thread.attention !== "archived" && ["agent", "user"].includes(thread.domain_source) && thread.domain) {
      counts.set(thread.domain, (counts.get(thread.domain) || 0) + 1);
    }
  }
  const names = [...counts.keys()].sort((a, b) => counts.get(b) - counts.get(a) || a.localeCompare(b)).slice(0, 20);
  $("checkpoint-domains").replaceChildren(...names.map(name => new Option(name, name)));
  $("checkpoint-edit-phase").value = cp?.phase || "discussion"; $("checkpoint-summary").value = cp?.summary || "";
  $("checkpoint-next").value = cp?.next_action || ""; $("checkpoint-actor").value = cp?.next_actor || "nobody";
  $("checkpoint-dialog").showModal(); $("checkpoint-summary").focus();
};
$("checkpoint-domain-reset").onclick = () => {
  $("checkpoint-domain").value = ""; $("checkpoint-domain").dataset.reset = "true"; $("checkpoint-domain").focus();
};
$("checkpoint-domain").oninput = () => {
  delete $("checkpoint-domain").dataset.reset; $("checkpoint-domain").dataset.edited = "true";
};
$("checkpoint-form").onsubmit = event => { event.preventDefault(); action(async () => {
  const payload = {phase: $("checkpoint-edit-phase").value, summary: $("checkpoint-summary").value,
    next_action: $("checkpoint-next").value, next_actor: $("checkpoint-actor").value};
  const domain = $("checkpoint-domain"), value = domain.value.trim();
  // Editing progress alone must not turn an automatic domain into an override.
  if (domain.dataset.reset || domain.dataset.edited || value !== domain.dataset.original) payload.domain = value || null;
  await api(threadPath(state.selected) + "/checkpoint", payload);
  $("checkpoint-dialog").close(); await refreshThread(); await refreshList();
}, $("checkpoint-form").querySelector("button.primary")); };
$("add-link").onclick = () => { $("link-form").reset(); $("link-dialog").showModal(); $("link-target").focus(); };
$("link-form").onsubmit = event => { event.preventDefault(); action(async () => {
  await api(threadPath(state.selected) + "/links", {kind: $("link-kind").value, label: $("link-label").value, target: $("link-target").value});
  $("link-dialog").close(); await refreshThread(); await refreshList();
}, $("link-form").querySelector("button.primary")); };
$("resume-browser").onclick = () => action(async () => {
  await api(threadPath(state.selected) + "/resume", {}); await refreshDetail(); await refreshList();
}, $("resume-browser"));
$("fork-thread").onclick = () => action(onHeaderThread(thread => forkThread(undefined, thread.thread_id)));
async function forkThread(onSuccess = () => {}, source = state.selected) {
  const selected = state.selected;
  if (state.forking) return;
  state.forking = true; renderStatus();
  try {
    const fork = await api(threadPath(source) + "/fork", {});
    onSuccess();
    await refreshList();
    // A response must not pull the user away from another thread they opened.
    if (state.selected === selected) await select(fork.thread_id);
  } finally { state.forking = false; renderStatus(); }
}
// Only presentation state crosses windows. The backend remains the sole owner
// of the provider session, active turn, transcript, queue and pending requests.
function setupConversationTransfer({state, document, select, goHome, renderStatus}) {
  const $ = id => document.getElementById(id);
  const panes = () => window.agentCoordPanes;
  const staged = new Map();
  const field = id => panes()?.active && panes().records.get(id)?.api
    ? (panes().records.get(id).input || panes().records.get(id).frame?.contentDocument?.getElementById("message"))
    : state.selected === id ? $("message") : null;
  return {
    empty: () => state.threadTabs.items.length === 0,
    capture(id, {validate = true} = {}) {
      const shell = panes(), record = shell?.records.get(id);
      const tab = state.threadTabs.items.find(item => item.thread_id === id) || record?.thread
        || [...state.threadTabs.projects.values()].flat().find(item => item.thread_id === id)
        || (state.drafts.has(id) || state.attachments.drafts.has(id) || state.mentions?.drafts.has(id) ? {thread_id: id} : null);
      if (!tab || id === "new-session") return null;
      if (validate && (state.transferLocks?.has(id) || record?.api?.canTransfer?.() === false || state.busy || state.sending?.size || state.attachments.pending(id) ||
          document.querySelector("dialog[open]") || record?.frame?.contentDocument?.querySelector("dialog[open]"))) return null;
      const thread = {...tab, ...state.conversations?.get(id)?.detail?.work_thread, ...record?.thread};
      const input = field(id), position = state.conversationPositions?.get(id) || state.conversations?.get(id);
      const draft = shell?.active && record ? record.api?.exportDraft() || record.initialDraft || shell.getDraft(id) : {
        text: input?.value ?? state.drafts.get(id) ?? "",
        images: state.attachments.items(id), mentions: state.mentions?.snapshot(id, input?.value ?? state.drafts.get(id) ?? "") || [],
        scroll: input ? state.timelineScroll?.position() ?? $("timeline").scrollTop : position?.scroll,
        following: input ? state.timelineScroll?.following : position?.following,
      };
      if (draft.images?.some(image => !image.url)) return null;
      let disclosures = [];
      try { disclosures = JSON.parse(sessionStorage.getItem("timeline-disclosures:" + id) || "[]"); }
      catch { /* Optional expansion state. */ }
      return {thread: {thread_id: id, title: thread.title}, cwd: thread.project_cwd || thread.cwd || state.projectCwd,
        sourceCwd: state.threadTabs.cwd, tabCount: state.threadTabs.items.length,
        draft: {...draft, following: draft.following ?? !Number.isFinite(draft.scroll), disclosures,
          selectionStart: input?.selectionStart, selectionEnd: input?.selectionEnd}};
    },
    lock(id, locked) {
      state.transferLocks ||= new Set();
      if (locked) state.transferLocks.add(id); else state.transferLocks.delete(id);
      panes()?.records.get(id)?.api?.setTransferLock?.(locked);
      renderStatus();
    },
    async stage(payload, transferId) {
      if (state.busy || state.sending?.size || document.querySelector("dialog[open]") ||
          panes()?.focusedRecord?.api?.canTransfer?.() === false)
        throw new Error("Finish the current action in the destination window before moving a tab there.");
      const id = payload.thread.thread_id;
      staged.set(transferId, {id, before: this.capture(id, {validate: false}), selected: state.selected,
        wasOpen: [...state.threadTabs.projects.values()].some(items => items.some(item => item.thread_id === id)),
        paneView: panes()?.active ? panes().viewId : null});
      this.lock(id, true);
      try {
        await this.restore(payload);
        return true;
      } catch (error) {
        await this.finish(transferId, false);
        throw error;
      }
    },
    async finish(transferId, committed) {
      const snapshot = staged.get(transferId);
      if (!snapshot) return !committed;
      staged.delete(transferId);
      const {id, before, wasOpen, selected, paneView} = snapshot;
      this.lock(id, false);
      if (!committed) {
        if (before) {
          await this.restore(before, {rollback: true});
          if (!wasOpen) await this.release(id, state.threadTabs.cwd, undefined, {retainDraft: true});
        }
        else await this.release(id);
        if (selected && selected !== id) await select(selected, {focus: false});
        else if (!selected) goHome({restoreDispatcher: false});
        if (paneView != null) panes()?.restoreView?.();
      }
      return true;
    },
    async restore(payload, {rollback = false} = {}) {
      const id = payload?.thread?.thread_id, draft = payload?.draft;
      if (typeof id !== "string" || !id || id === "new-session" || !draft || typeof draft.text !== "string")
        throw new Error("The detached conversation state is invalid.");
      const existing = this.capture(id, {validate: false});
      if (!rollback && existing && (existing.draft.text || existing.draft.images?.length) &&
          JSON.stringify([existing.draft.text, existing.draft.images, existing.draft.mentions]) !==
          JSON.stringify([draft.text, draft.images, draft.mentions]))
        throw new Error("This window already has a different draft for this conversation.");
      if (panes()?.active || state.dispatchDock?.active) goHome({restoreDispatcher: false});
      state.drafts.set(id, draft.text);
      state.attachments.drafts.set(id, draft.images || []);
      state.mentions?.restore(id, draft.text, draft.mentions || []);
      const disclosures = Array.isArray(draft.disclosures) ? draft.disclosures : [];
      try { sessionStorage.setItem("timeline-disclosures:" + id, JSON.stringify(disclosures)); }
      catch { /* Optional expansion state. */ }
      if (state.conversations?.has(id)) state.conversations.get(id).disclosures = new Set(disclosures);
      (state.conversationPositions ||= new Map()).set(id, {scroll: draft.scroll || 0, following: draft.following === true});
      if (state.selected !== id) await select(id, {focus: false});
      if (state.selected !== id || state.detail?.work_thread?.thread_id !== id)
        throw new Error("The conversation could not be opened. Its original tab is still available.");
      $("message").value = draft.text;
      state.drafts.set(id, draft.text);
      state.threadTabs.open({...payload.thread, project_cwd: payload.cwd});
      if (Number.isFinite(draft.selectionStart)) $("message").setSelectionRange(draft.selectionStart, draft.selectionEnd);
      renderStatus(); state.resizeComposer?.();
      // Wait for the composer and transcript to receive their final geometry.
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      if (draft.following) state.timelineScroll?.latest();
      else if (Number.isFinite(draft.scroll)) {
        if (state.timelineScroll) state.timelineScroll.restore(draft.scroll);
        else $("timeline").scrollTop = draft.scroll;
      }
      $("message").focus({preventScroll: true});
      return true;
    },
    discard(id) {
      state.drafts.delete(id); state.attachments.drafts.delete(id); state.mentions?.drafts.delete(id);
    },
    async release(id, cwd = state.projectCwd, expected, {retainDraft = false} = {}) {
      if (expected) {
        // Unrelated sends/dialogs may start in another tab while the target
        // loads. Only an actual draft change can invalidate this commit.
        const current = this.capture(id, {validate: false});
        const content = draft => JSON.stringify([draft?.text, draft?.images || [], draft?.mentions || []]);
        if (!current || content(current.draft) !== content(expected.draft))
          throw new Error("Your draft changed while the window was opening. The original tab has been kept.");
      }
      if (retainDraft) {
        const draft = this.capture(id, {validate: false})?.draft;
        if (draft) {
          state.drafts.set(id, draft.text); state.attachments.drafts.set(id, draft.images || []);
          state.mentions?.restore(id, draft.text, draft.mentions || []);
        }
      }
      // Closing a tab is navigation only; it never closes/stops its conversation.
      if (cwd === state.threadTabs.cwd) await state.threadTabs.close(id, {force: true});
      else {
        const items = state.threadTabs.projects.get(cwd) || [], index = items.findIndex(item => item.thread_id === id);
        if (index >= 0) items.splice(index, 1);
        if (state.threadTabs.selections.get(cwd) === id) state.threadTabs.selections.set(cwd, items[Math.min(index, items.length - 1)]?.thread_id || null);
        state.threadTabs.save(false, cwd);
      }
      const shell = panes();
      for (const [key, layout] of shell?.layouts || []) {
        const slot = layout.groups.findIndex(group => group.includes(id));
        if (slot < 0) continue;
        const group = layout.groups[slot]; group.splice(group.indexOf(id), 1);
        if (!group.length) paneLayout.removeGroup(layout, slot);
        else if (layout.tabs[slot] === id) layout.tabs[slot] = group[0];
        layout.order = layout.order.filter(value => value !== id);
        if (layout.selected === id) layout.selected = layout.tabs[0];
        layout.maximized = null;
        if (!layout.groups.length) {
          shell.layouts.delete(key);
          if (shell.active && shell.viewId === key) { shell.leave(); goHome({restoreDispatcher: false}); }
        } else if (shell.active && shell.viewId === key) { shell.render(); shell.focus(layout.selected); }
      }
      const record = shell?.records.get(id);
      record?.api?.destroy?.();
      record?.element?.remove();
      record?.frame?.remove(); shell?.records.delete(id);
      // Prevent navigation history from restoring the moved draft in this window.
      if (!retainDraft) this.discard(id);
    },
  };
}

function setupComposerSizing(input) {
  let frame = 0, width, draftHeight;
  const resize = () => {
    if (frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      if (!input.getClientRects().length) return;
      // Reset before measuring so deleting text also shrinks the composer.
      // CSS retains the height limits for desktop, mobile, and tiled chats.
      input.style.height = "auto";
      input.style.height = input.scrollHeight + "px";
    });
  };
  input.addEventListener("input", resize);
  const observer = new ResizeObserver(entries => {
    const {width: nextWidth, height} = entries[0].contentRect;
    if (state.selected === "new-session") {
      // A visual keyboard can shorten the editor without a width or input event.
      // Follow an end caret only if the user was already reading the last line.
      if (height > 0 && height < draftHeight && document.activeElement === input &&
          input.selectionStart === input.value.length && input.scrollHeight > height) {
        const hiddenBelow = input.scrollHeight - input.scrollTop - draftHeight;
        if (hiddenBelow < parseFloat(getComputedStyle(input).lineHeight)) input.scrollTop = input.scrollHeight;
      }
      draftHeight = height;
    }
    if (nextWidth !== width) { width = nextWidth; resize(); }
  });
  observer.observe(input);
  window.addEventListener("resize", resize);
  resize();
  return resize;
}
async function boot() {
  const refreshTimeFormats = () => { messageTimeFormats = null; };
  window.addEventListener("languagechange", refreshTimeFormats);
  window.addEventListener("focus", refreshTimeFormats);
  const historyNavigation = new agentCoordNavigation.HistoryNavigation(window);
  state.permissionMenu = new PermissionMenu({document, view: window});
  state.threadInstructions = new ThreadInstructions({document, api, reportError: errorAlerts.toast, onNewThread: options => action(() => newSessionWithInstructions(options))});
  state.resizeComposer = setupComposerSizing($("message"));
  state.timelineScroll = new ConversationScroll($("timeline"), $("jump-to-latest"));
  state.responseActions = new ResponseActions({timeline: $("timeline"), input: $("message"), composer: $("composer"),
    canDiscuss: () => !!state.selected && !$("conversation").hidden && !$("composer").hidden && !$("message").disabled,
    onHold: () => state.timelineScroll.hold(), onError: showError});
  if (!state.paneMode) {
    let storage; try { storage = localStorage; } catch { /* Optional preference. */ }
    state.dispatchDock = new DispatchUI.Dock({document, view: window, storage,
      open: id => action(() => select(id)), dismiss: receipt => action(async () => {
        await api(sessionPath(state.selected) + "/dispatch", {action: "dismiss", id: receipt});
        await refreshDetail();
      }), onExpand: expanded => {
        notifications?.syncFocus();
        if (expanded) {
          state.timelineScroll?.layout();
          const work = state.detail?.work_thread;
          if (work && !state.detailRefreshing && state.dispatchDock?.active === work.thread_id) {
            action(() => api(threadPath(work.thread_id), {seen: true, auto_handle: true, seen_checkpoint_id: work.checkpoint?.id || 0,
              seen_completion_id: work.turn_completion?.id || 0}));
          }
        }
      }});
  }
  const initialNavigation = agentCoordNavigation.initialLink(location);
  const initialThread = decodeURIComponent(location.hash.slice(1));
  const initialDispatcher = new URLSearchParams(location.search).get("dispatcher");
  const initialMessage = new URLSearchParams(location.search).get("message");
  if (initialThread && /^\d+$/.test(initialMessage || "")) state.messageTarget = {thread: initialThread, id: initialMessage};
  // Consume the jump once; new tiled frames inherit the remaining page query.
  if (initialMessage !== null) {
    const clean = new URL(location.href);
    clean.searchParams.delete("message");
    history.replaceState(history.state, "", clean.pathname + clean.search + clean.hash);
  }
  state.config = await api("config");
  if (state.config.remote && !state.paneMode) {
    const banner = $("frontend-update"), reloadButton = $("frontend-reload");
    const documentBusy = doc => doc.querySelector('dialog[open], [data-recording="true"]') ||
      doc.getElementById("message")?.value;
    state.frontendRefresh = createFrontendRefresh({
      loadedVersion: document.querySelector('meta[name="frontend-asset-version"]')?.content,
      storage: () => window.sessionStorage,
      busy: () => Boolean(documentBusy(document) || state.sending?.size ||
        [...state.drafts.values()].some(Boolean) ||
        [...(state.projectDrafts?.values() || [])].some(draft => draft.text) ||
        [...(state.attachments?.drafts.values() || [])].some(items => items.length) ||
        [...(window.agentCoordPanes?.records.values() || [])].some(({frame, initialDraft}) =>
          frame?.contentDocument && documentBusy(frame.contentDocument) ||
          initialDraft?.text || initialDraft?.images?.length)),
      showPrompt: (visible, blocked) => {
        banner.hidden = !visible;
        reloadButton.disabled = blocked;
        const status = $("frontend-update-status");
        const message = blocked ? "Update ready. Finish your current work to reload." : "Update ready.";
        if (status.textContent !== message) status.textContent = message;
      },
      reload: () => location.reload(),
    });
    reloadButton.onclick = () => state.frontendRefresh.reloadWhenReady();
    for (const event of ["input", "close"]) {
      document.addEventListener(event, () => state.frontendRefresh.updatePrompt(), true);
    }
    state.frontendRefresh.observe(state.config.frontendAssetVersion);
  }
  if (state.config.interactionContinuity === true) {
    state.updateSubmissions = new UpdateSubmissionChanges({
      load: (id, after, signal) => api("update-submissions?thread=" + encodeURIComponent(id) +
        "&after=" + after, undefined, {signal}),
      receive: (id, records) => {
        if (id !== state.selected) return;
        const detail = state.conversations?.get(id)?.detail;
        const wasWaiting = state.outgoing.pendingTransferCounts.has(id);
        if (state.outgoing.transfers(id, records, detail) && state.timelineThread === id)
          state.outgoing.update(document, $("timeline"), id, detail);
        if (wasWaiting !== state.outgoing.pendingTransferCounts.has(id)) renderStatus();
      }
    });
    // Tiled conversations share the workspace window's existing provider stream.
    const owner = state.paneMode ? window.parent : window;
    const refreshReceipts = event => state.updateSubmissions.invalidate(event.detail);
    owner.addEventListener("agent-coord-update-submissions", refreshReceipts);
    state.updateSubmissions.select(state.selected);
    window.addEventListener("pagehide", () => {
      owner.removeEventListener("agent-coord-update-submissions", refreshReceipts);
      state.updateSubmissions.select(null);
    });
    window.addEventListener("pageshow", event => {
      if (!event.persisted) return;
      owner.addEventListener("agent-coord-update-submissions", refreshReceipts);
      state.updateSubmissions.select(state.selected);
    });
  }
  state.activity = globalThis.ActivityCollector?.bind({window, document, state, api});
  state.schedules = new ScheduledPromptsUI({document, api, openThread: select, onError: showError,
    supportsRecurrence: state.config.recurringSchedules === true,
    supportsWindows: state.config.scheduleWindows === true,
    onChange: () => renderList(),
    getThread: id => state.sessions.find(thread => thread.thread_id === id) ||
      (state.detail?.work_thread?.thread_id === id ? state.detail.work_thread : null),
    getDraft: () => {
      const pending = isSessionDraft() && !state.newSessionDraft.createdId && globalThis.ThreadInstructions
        ? ThreadInstructions.normalized(state.newSessionDraft.binding) : {};
      if (pending.system_instructions || pending.primary_agent)
        throw new Error("Scheduled prompts start threads without custom instructions. Send now, or clear the instructions first.");
      const current = state.detail?.session;
      const settings = current ? {...current} : {...sessionContext(), client: "codex"};
      const thread = state.detail?.work_thread;
      for (const key of ["repository_id", "project_id"]) {
        if (thread && key in thread) settings[key] = thread[key];
      }
      return {settings, source: composerScheduleRecipient(), composerId: composerDraftId(), message: state.selected ? $("message").value : "",
        images: state.attachments?.items(composerDraftId()) || [], mentions: state.mentions?.snapshot() || []};
    },
    onSaved: draft => {
      if (draft.composerId && draft.composerId === composerDraftId() && draft.source === composerScheduleRecipient() &&
          $("message").value === draft.message) {
        $("message").value = "";
        persistentConversationCache.saveDraft(state.selected, "");
        renderStatus();
      }
    }});
  state.mentions = new ThreadMentions({input: $("message"), menu: $("thread-mentions"), references: $("thread-references"),
    getThread: () => composerDraftId(),
    getWorkspace: () => state.detail?.session?.cwd || state.detail?.work_thread?.cwd || state.config.cwd,
    loadFiles: async query => {
      const root = state.detail?.session?.cwd || state.detail?.work_thread?.cwd || state.config.cwd;
      return root ? (await api("files/search", {root, query})).entries : [];
    },
    loadThreads: async () => {
      const results = await Promise.all([api("threads"), api("threads?archived=true")]);
      return [...results[0].data, ...results[1].data];
    },
    canComplete: () => state.slashCommands?.query()?.kind !== "skill" && !!state.detail?.work_thread?.browser_session && !$("composer").hidden && !sessionBusy() &&
      state.detail.work_thread.attention !== "archived" && !state.closing.has(state.selected),
    onChange: () => {
      if (typeof persistentConversationCache !== "undefined") persistentConversationCache.saveDraft(state.selected, $("message").value);
      else state.drafts.set(state.selected, $("message").value);
      state.resizeComposer?.(); globalThis.agentCoordPane?.saveDraft();
    }});
  state.slashCommands = new ChatSlashCommands({input: $("message"), menu: $("slash-commands"),
    getThread: () => state.selected,
    getSession: () => ({...state.detail?.session,
      model: state.detail?.session?.model || (state.detail?.session && effectiveSessionSettings(state.detail.session).model),
      cwd: state.detail?.session?.cwd || state.detail?.work_thread?.cwd || state.config?.cwd}),
    catalogs: (state.modelCatalogs ||= new Map()),
    getModelClients: sessionModelClients,
    onSelectModel: selectDraftModel,
    loadModels: loadModelCatalog,
    loadSkills: async session => (await api("skills", {client: session.client || "codex", cwd: session.cwd})).data,
    onComplete: ({apply}) => {
      // Only a complete single-line local command can be applied here. Skill
      // insertion and Tab completion must never submit a model prompt.
      if (apply && !/[\r\n]/.test($("message").value.trim())) action(sendMessage);
    },
    canComplete: () => !!state.detail?.work_thread?.browser_session && !$("composer").hidden && !sessionBusy() &&
      state.detail.work_thread.attention !== "archived" && !state.closing.has(state.selected),
    onReplace: (start, end, text) => state.mentions?.draft().edit(start, end, text),
    onChange: () => {
      state.mentions?.render();
      if (typeof persistentConversationCache !== "undefined") persistentConversationCache.saveDraft(state.selected, $("message").value);
      else state.drafts.set(state.selected, $("message").value);
      state.resizeComposer?.(); globalThis.agentCoordPane?.saveDraft();
    }});
  state.attachments = new ChatImageAttachments({document, getThread: () => composerDraftId(),
    canAttach: () => !!state.detail?.work_thread?.browser_session && state.detail.work_thread.attention !== "archived" && !state.closing.has(state.selected) && !state.transferLocks?.has(state.selected),
    onChange: renderStatus, onError: showError});
  state.attachments.bind();
  $("message").addEventListener("input", () => {
    if (!state.selected) return;
    if (typeof persistentConversationCache !== "undefined") persistentConversationCache.saveDraft(state.selected, $("message").value);
    else state.drafts.set(state.selected, $("message").value);
  });
  const turnTimer = setInterval(() => { if (!document.hidden) renderTurnElapsed(); }, 1000);
  window.addEventListener("pagehide", () => clearInterval(turnTimer), {once: true});
  window.addEventListener("focus", () => refreshBackgroundView({reconcile: true}));
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { suspendConversationReads(); return; }
    if (state.timelineStale) { renderTimeline(); renderStatus(); }
    resetConversationRecovery();
    refreshBackgroundView({reconcile: true});
  });
  window.addEventListener("pagehide", suspendConversationReads);
  window.addEventListener("online", () => { resetConversationRecovery(); refreshBackgroundView({reconcile: true}); });
  if (state.paneMode) {
    await setupPaneConversation({state, document, api, select, refreshDetail, refreshThread, applyEvent, scheduleDetail, renderStatus, showError});
    return;
  }
  const Notifications = state.config.remote ? PhoneNotifications : TurnNotifications;
  notifications = new Notifications({
    button: $("notifications"),
    distinguish: () => state.config.notificationPreferences?.distinguish_standing !== false,
    api,
    claim: async completion_id => (await api("notifications/claim", {completion_id})).claimed,
    claimApproval: async request_key => (await api("notifications/claim", {request_key})).claimed,
    claimSnooze: async snooze_id => (await api("notifications/claim", {snooze_id})).claimed,
    selected: () => window.agentCoordPanes?.active ? window.agentCoordPanes.selected :
      state.dispatchDock?.active && !state.dispatchDock.expanded ? null : state.selected,
    openThread: select,
    onError: showError,
  });
  if (state.config.remote) notifications.start().catch(showError);
  let windowStorage, preferences;
  try { windowStorage = sessionStorage; } catch { /* Session storage is optional. */ }
  try { preferences = localStorage; } catch { /* Views work without persistent storage. */ }
  state.overviewPreferences = preferences;
  state.overviewLayout = new OverviewLayout({document, window, storage: preferences,
    canNavigate: () => !document.querySelector("dialog[open]"),
    onChange: (_mode, {navigate}) => { state.listSignature = ""; if (navigate) goHome({restoreDispatcher: false}); else renderList(); }});
  const desktop = window.agentCoordDesktop;
  state.conversationWindow = desktop?.conversationWindow === true;
  // Web apps must survive a discarded browser session on iPad/iPhone. Only
  // temporary native conversation windows keep their working set in session storage.
  const workspaceStorage = state.conversationWindow ? windowStorage : preferences || windowStorage;
  const legacyWorkspaceStorage = state.conversationWindow ? null : windowStorage;
  const publishDesktopProjects = async snapshot => {
    try {
      await api("desktop-projects", {windowId: state.sourceWindowId, projects: snapshot.projects, active: snapshot.active});
    } catch (error) {
      // The local selection stays in the window and publishes on reconnection.
      if (error.code !== "coordinator_offline") throw error;
    }
  };
  state.folders = new WorkingFolders({storage: workspaceStorage, fallbackStorage: legacyWorkspaceStorage, preferences,
    key: (state.conversationWindow ? desktop.windowId : desktop?.folderSlot) || "browser", scope: state.config.workspaceRoot || "", api,
    onChange: desktop ? snapshot => publishDesktopProjects(snapshot).catch(showError) : null});
  const upgradeProjectTabs = state.folders.needsProjectUpgrade;
  const projectQuery = new URLSearchParams(location.search);
  state.workspaceProjects = (await api("workspace-projects")).data;
  // Browsers copy sessionStorage into a new window. Explicitly opening a
  // project there must not duplicate the originating window's project tabs.
  if (projectQuery.get("new_project") === "1") state.folders.reset();
  else await state.folders.restore(state.config.workspaceRoot).catch(showError);
  if (upgradeProjectTabs && projectQuery.get("new_project") !== "1") {
    const active = state.folders.selected?.cwd;
    for (const project of state.workspaceProjects) {
      if (project.default_cwd && !state.folders.projects.some(item => item.id === project.id)) state.folders.adopt({...project, cwd: project.default_cwd});
    }
    if (active) state.folders.activate(active);
  }
  const initialDirectory = projectQuery.get("directory");
  if (initialDirectory) await state.folders.open(initialDirectory).catch(showError);
  // Desktop tabs seed a device that has no projects of its own: a new device, or
  // one whose saved projects could not be restored. The user's own Close wins.
  if (state.config.remote && !state.folders.projects.length && !state.folders.closedByUser) {
    const shared = await api("desktop-projects").catch(error => { showError(error); return null; });
    if (shared?.projects?.length) await state.folders.replace(shared.projects, shared.active).catch(showError);
    // With no desktop window open, the host's own projects are the selection.
    if (!state.folders.projects.length) {
      const hosted = state.workspaceProjects.filter(project => project.default_cwd);
      for (const project of hosted) state.folders.adopt({...project, cwd: project.default_cwd});
      if (hosted.length) state.folders.activate(hosted[0].default_cwd);
    }
  } else if (!state.config.remote && desktop) {
    await publishDesktopProjects(state.folders.snapshot()).catch(showError);
    window.addEventListener("pagehide", () => fetch("/api/browser/desktop-projects", {
      method: "POST", keepalive: true,
      headers: {"Content-Type": "application/json", "X-Agent-Coord-Token": state.config.token},
      body: JSON.stringify({windowId: state.sourceWindowId, projects: [], active: ""}),
    }).catch(() => {}), {once: true});
  }
  state.folderPicker = new FolderPicker({document, folders: state.folders, api, desktop, remote: state.config.remote,
    onError: showError, onOpened: switchProject,
    hostProjects: () => state.workspaceProjects || [], hasThreads: () => !!state.sessions?.length,
    reportError: errorAlerts.toast, getDraft: () => isSessionDraft() ? state.newSessionDraft : null,
    onWorkingDirectory: updateDraftWorkingDirectory});
  state.projectTabs = new ProjectTabs({document, folders: state.folders, onSwitch: switchProject, onError: showError,
    getLayout: () => state.overviewLayout.mode});
  savedViews = new SavedViews({document, api, storage: windowStorage, preferences,
    getLayout: () => state.overviewLayout.mode,
    onRefresh: refreshList,
    notify: (...args) => state.threadActions.notify(...args),
    scope: (state.config.workspaceRoot || "") + ":" + (desktop?.folderSlot || "browser"),
    onSwitch: async () => { goHome(); await refreshList(); window.agentCoordPanes?.restoreView(); }, onError: showError});
  state.projectCwd = state.folders.selected?.cwd || "";
  state.sidecars = new SidecarsUI({document, api, getThreads: () => state.sessions, openThread: select, onError: showError});
  if (globalThis.ReviewUI) state.reviewUI = new ReviewUI({document, api, reportError: errorAlerts.toast, onError: showError, changed: renderStatus});
  window.addEventListener("pagehide", () => clearInterval(state.sidecars.timer), {once: true});
  let askStorage; try { askStorage = localStorage; } catch { /* Reply marks then last for this page. */ }
  const askThread = id => state.sessions?.find(thread => thread.thread_id === id)
    || (state.selected === id ? state.detail?.work_thread : state.conversations?.get(id)?.detail?.work_thread);
  state.asks = new AsksUI({document, api, navigate: url => window.agentCoordNavigate(url), onError: showError,
    kinds: Boolean(state.config.askKinds), replyRecords: state.config.askReplies === true, ownerReplies: state.config.askOwners === true,
    reopenEnabled: state.config.askReopen === true, storage: askStorage,
    threadInfo: askThread, mobileMedia: state.mobileChat?.media,
    onInspectorLayout: () => { layoutContext(); state.timelineScroll?.layout(); },
    reportError: errorAlerts.toast,
    // A reply sent from an ask is a message in its conversation; show it there at once.
    messageSent: id => { if (id === state.selected) scheduleDetail(); },
    // Where text for a conversation's message goes: its composer when it is open, else its saved
    // draft, which opening the conversation restores. Null when the conversation takes no messages.
    openComposer: async id => {
      if (state.selected === id) return !$("composer").hidden && !$("message").disabled ? $("message") : null;
      const thread = askThread(id);
      if (thread && (!thread.browser_session || thread.attention === "archived")) { action(() => select(id)); return null; }
      return {get value() { return state.drafts.get(id) || ""; }, set value(text) { state.drafts.set(id, text); },
        focus() { action(() => select(id)); }};
    }});
  state.asks.refresh().catch(showError);
  const sidecarButton = document.createElement("button");
  sidecarButton.id = "attach-sidecar"; sidecarButton.type = "button"; sidecarButton.className = "quiet thread-menu-action";
  sidecarButton.textContent = "Attach sidecar…"; sidecarButton.hidden = true;
  sidecarButton.onclick = () => action(() => state.sidecars.open(state.detail?.work_thread));
  $("close-when-done").before(sidecarButton);
  await savedViews.setProject(state.projectCwd, state.folders?.selected?.id);
  state.viewDrops = ViewDrops.create({document, api,
    getThread: id => state.closing.has(id) || state.updatingThreads.has(id) ? null
      : state.sessions.find(thread => thread.thread_id === id),
    getViews: () => savedViews.items.filter(view => view.kind === "group").map(view => ({...view,
      ...savedViews.effective(view), cwd: savedViews.cwd, pending: savedViews.saves.has(view.id)})),
    getProjects: () => state.organization.projects,
    onChanged: async thread => {
      await refreshList();
      if (state.selected === thread.thread_id) await refreshThread();
    },
    notify: (...args) => state.threadActions.notify(...args), onError: showError});
  state.threadTabs = new ThreadTabs({document, container: $("conversation-tabs"),
    onOverviewMenu: (anchor, event) => state.overviewLayout.open(anchor, event),
    threadActions: state.threadActions, onRename: persistThreadTitle,
    storage: workspaceStorage, fallbackStorage: legacyWorkspaceStorage,
    scope: (state.config.workspaceRoot || "") + ":" + ((state.conversationWindow ? desktop.windowId : desktop?.folderSlot) || "browser"),
    onError: showError, onScratchpad: openProjectScratchpad,
    onSelect: async id => {
      if (await globalThis.agentCoordPanes?.selectTab(id)) return;
      // Explicit overview tiling and dispatcher workspaces remain separate destinations.
      if (globalThis.agentCoordPanes?.active || state.dispatchDock?.active) goHome({restoreDispatcher: false});
      if (id) await select(state.threadTabs.conversationFor(id), {tabId: id});
      else goHome({restoreDispatcher: false});
    }});
  state.threadTabs.setProject(state.projectCwd);
  setupPaneShell({state, document, api, select, goHome, refreshList, showError, notifications: () => notifications,
    getView: () => state.projectCwd + ":" + savedViews.activeId,
    getThreads: () => threadsInProject(state.sessions).filter(thread => threadViews.matches(thread, savedViews.read().filters))});
  if (state.conversationWindow) {
    const closePane = state.threadTabs.onClose;
    state.threadTabs.onClose = async id => {
      const handled = await closePane?.(id);
      if (!state.threadTabs.items.length) {
        // Let tab/draft cleanup finish before the native view is released.
        setTimeout(() => {
          if (!state.threadTabs.items.length) desktop.closeConversationWindow().catch(showError);
        }, 0);
        return true;
      }
      return handled;
    };
    $("conversation-add-tab").onclick = () => newSession().catch(showError);
  }
  state.dispatchWorkspace = new DispatcherWorkspace.Workspace({document, view: window, storage: preferences,
    panes: window.agentCoordPanes, fetchThread: id => api(threadPath(id)), onError: showError,
    dismissThread: async thread => {
      await markThreadHandled(thread);
      state.dispatchWorkspace.update(state.viewThreads, state.detail);
    },
    openDispatcher: () => state.dispatchDock.expand(true)});
  setupRollUp({document, state, api, select, action, markHandled: markThreadHandled});
  window.addEventListener("agent-coord-pane-state", () => {
    if (window.agentCoordPanes?.active) {
      state.rollUp.stop();
      if (!window.agentCoordPanes.tabLayout) state.threadTabs?.suspend();
    }
  });
  const inventoryProject = state.projectCwd;
  const inventoryReady = refreshList({priority: initialThread ? "low" : "auto"}).then(() => {
    if (state.projectCwd === inventoryProject) savedViews.restoreScroll();
  });
  // A direct conversation has its own detail and history routes.
  if (initialThread && initialThread !== "new-session" && !initialNavigation && !initialDispatcher) {
    inventoryReady.catch(showError);
  } else await inventoryReady;
  connect();
  navigation = new agentCoordNavigation.Router({api, history, location, windowId: state.sourceWindowId, onError: showError,
    blocked: () => Boolean(document.querySelector("dialog[open]") || window.agentCoordPanes?.focusedRecord?.frame?.contentDocument?.querySelector("dialog[open]")),
    capture: () => ({directory: state.projectCwd, viewId: savedViews.activeId, ...savedViews.read(),
      ...(savedViews.current().kind === "group" ? {groupId: savedViews.current().projectId} : {}),
      ...(state.projectScratchpad?.tabActive ? {scratchpad: true} : {}),
      ...(state.dispatchWorkspace?.active ? {dispatcher: state.dispatchWorkspace.id} : {}),
      ...(state.threadTabs?.selected && state.threadTabs.selected !== state.selected ? {conversationTab: state.threadTabs.selected} : {}),
      tiled: Boolean(window.agentCoordPanes?.active && !state.dispatchWorkspace?.active),
      thread: window.agentCoordPanes?.active ? window.agentCoordPanes.selected : state.dispatchDock?.active ? null : state.selected}),
    apply: async route => {
      if (route.kind === "thread") {
        // Message results open a full conversation so an exact target is visible
        // even when the overview previously used tiled panes.
        if (route.item && window.agentCoordPanes?.active) goHome();
        await openSearchTarget(route);
      }
      else if (route.kind === "view") {
        const views = (await api("views")).data;
        const view = views.find(item => item.id === route.id);
        if (view?.cwd) await openProjectDirectory(view.cwd);
        savedViews.sync(views);
        await savedViews.activate(route.id);
        goHome();
      } else {
        // Old repository links still open the corresponding directory project.
        const repository = state.organization.repositories.find(item => item.id === route.filters.repository);
        if (repository) await openProjectDirectory(repository.root);
        const group = state.organization.projects.find(item => item.id === route.filters.project);
        if (group?.cwd) await openProjectDirectory(group.cwd);
        if (group) await savedViews.openGroup(group.id);
        else await savedViews.overview({...route.filters, repository: ""});
        goHome();
      }
    },
    restore: async snapshot => {
      if (snapshot.directory) await openProjectDirectory(snapshot.directory);
      else if (snapshot.directory === "" && state.projectCwd) { state.folders.activate(""); await switchProject({restoreConversation: false}); }
      if (snapshot.viewId === "all") await savedViews.overview(snapshot.filters, snapshot.group_by);
      else await savedViews.activate(snapshot.viewId, false, {revealGroup: !snapshot.thread});
      if (snapshot.dispatcher) await select(snapshot.dispatcher, {dock: true, focus: false});
      else if (snapshot.tiled) window.agentCoordPanes?.restoreView();
      else goHome();
      if (snapshot.thread) await select(snapshot.thread, {tabId: snapshot.conversationTab || null});
      else if (snapshot.scratchpad) openProjectScratchpad();
    },
  });
  window.agentCoordNavigate = (url, options) => navigation.open(url, options);
  window.addEventListener("agent-coord-pane-state", () => { if (window.agentCoordPanes?.active) navigation.remember(); });
  document.addEventListener("click", event => {
    const link = event.target.closest("a[href]");
    if (!link?.getAttribute("href")?.startsWith("agentcoord:") || event.button !== 0) return;
    event.preventDefault();
    navigation.open(link.getAttribute("href"));
  });
  if (initialNavigation) await navigation.open(initialNavigation, {push: false});
  if (initialDispatcher) await select(initialDispatcher, {dock: true, focus: false});
  if (initialThread && initialThread !== initialDispatcher) {
    const home = state.threadTabs.destination();
    await select(initialThread, {tabId: home && state.threadTabs.conversationFor(home) === initialThread ? home : null});
  }
  if (!initialThread && !initialDispatcher && projectQuery.get("scratchpad") === "1") openProjectScratchpad();
  if (!initialNavigation && !initialThread && !initialDispatcher && projectQuery.get("scratchpad") !== "1") {
    await restoreProjectTab().catch(showError);
  }
  if (initialThread && /^\d+$/.test(initialMessage || "")) focusAgentMessage(initialMessage);
  state.dispatchReady = true;
  syncDispatcherOverview();
  navigation.remember();
  window.agentCoordConversationTransfer = setupConversationTransfer({state, document, select, goHome, renderStatus});
  await historyNavigation.ready(navigation);
  window.agentCoordDesktop?.navigationReady();
  if (state.config.remote) await notifications.ready();
  // Checkpoints written by terminal agents arrive through SSE when connected;
  // fall back to 5-second background reconciliation only while SSE is disconnected.
  let activityLabels = "";
  const metadataTimer = setInterval(() => {
    if (!globalThis.agentCoordEventsConnected) refreshBackgroundView();
    if (document.hidden) return;
    const labels = state.sessions.filter(thread => ["running", "working"].includes(thread.status) || thread.response_state === "working")
      .map(thread => thread.thread_id + ":" + threadGrouping.status(thread).label).join("|");
    if (labels !== activityLabels) { activityLabels = labels; requestListPaint(); }
  }, 5000);
  window.addEventListener("pagehide", () => clearInterval(metadataTimer), {once: true});
  window.addEventListener("pagehide", () => savedViews.remember());
}
boot().catch(showError);
