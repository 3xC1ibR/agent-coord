"use strict";

// The active workspace supplies the default launch directory, while groups may
// organize threads across repositories and directories.
function newThreadContext(organization, filters, folder) {
  const project = organization.projects.find(item => item.id === filters.project);
  if (filters.project && filters.project !== "__none__" && !project)
    throw new Error("This group is unavailable. Choose another group.");
  return {cwd: folder?.cwd || project?.cwd || "", project_id: project?.id || null, ...(folder?.id ? {workspace_project_id: folder.id} : {})};
}

function inDirectory(thread, cwd, {projectIds} = {}) {
  if (!cwd || cwd === "all") return true;
  if (!thread) return false;
  const prefix = cwd.endsWith("/") ? cwd : cwd + "/";
  const matchesPath = path => typeof path === "string" && (path === cwd || (cwd !== "/" && path.startsWith(prefix)));
  const threadDir = thread.project_cwd || thread.cwd || "";
  return matchesPath(threadDir) ||
    Boolean(thread.orchestration_workspaces?.some(matchesPath)) ||
    Boolean(thread.workspace_cwds?.includes(cwd) || thread.workspace_cwds?.some(matchesPath)) ||
    Boolean(thread.project_id && projectIds?.has?.(thread.project_id));
}

function inProject(thread, project) {
  const identity = typeof project === "object" ? project?.id : project;
  return !identity || identity === "all" ? true : !!thread && thread.workspace_project_id === identity;
}

class WorkingFolders {
  constructor({storage, fallbackStorage, preferences, key = "browser", scope = "", api, onChange}) {
    this.storage = storage; this.preferences = preferences; this.api = api;
    this.onChange = onChange;
    this.key = "agent-coord.folder." + key + ":" + scope;
    this.recentKey = "agent-coord.folders.recent:" + scope;
    this.selected = null; this.projects = []; this.hasSavedState = false;
    // True only after the user closed the last project on this device.
    this.closedByUser = false;
    try {
      const saved = JSON.parse(storage?.getItem(this.key) ?? fallbackStorage?.getItem(this.key) ?? "null");
      // Older clients wrote an empty snapshot during bootstrap, and marked one
      // closed when a restore failed while the backend restarted. Only the
      // user's own close is authoritative, and only it carries closedByUser.
      this.closedByUser = Array.isArray(saved?.projects) && !saved.projects.length && saved.closedByUser === true;
      this.hasSavedState = (Array.isArray(saved?.projects) && (saved.projects.length > 0 || this.closedByUser))
        || typeof saved?.cwd === "string" && !!saved.cwd;
      const projects = Array.isArray(saved?.projects) ? saved.projects : saved?.cwd ? [saved] : [];
      this.projects = projects.filter(item => typeof item?.cwd === "string" && item.cwd);
      this.needsProjectUpgrade = this.projects.length > 0 && saved.workspaceProjectsVersion !== 1 && saved.closed !== true;
      this.selected = this.projects.find(item => item.cwd === saved?.active) || this.projects[0] || null;
    } catch { /* Optional preferences. */ }
  }
  recent() {
    try {
      const items = JSON.parse(this.preferences?.getItem(this.recentKey) || "[]");
      return Array.isArray(items) ? items.filter(item => typeof item === "string").slice(0, 12) : [];
    } catch { return []; }
  }
  async open(path) {
    const folder = await this.api("workspaces/open", {path});
    return this.adopt(folder);
  }
  // The server looked and refused: the folder is gone or outside the workspace.
  // Anything else (no response, a restart, maintenance) says nothing about the folder.
  static refused(error) {
    const status = error?.status;
    return Number.isInteger(status) && status >= 400 && status < 500 && ![401, 403, 408, 429].includes(status);
  }
  adopt(folder) {
    this.selected = folder; this.closedByUser = false;
    const index = this.projects.findIndex(item => item.cwd === folder.cwd);
    if (index < 0) this.projects.push(folder);
    else this.projects[index] = folder;
    this.save();
    try {
      this.preferences?.setItem(this.recentKey, JSON.stringify([folder.cwd, ...this.recent().filter(p => p !== folder.cwd)].slice(0, 12)));
    } catch { /* The in-memory selection still works when storage is unavailable. */ }
    return folder;
  }
  save() {
    this.hasSavedState = true;
    const closed = !this.projects.length && this.closedByUser;
    try { this.storage?.setItem(this.key, JSON.stringify({workspaceProjectsVersion: 1, projects: this.projects, active: this.selected?.cwd || "", closed, closedByUser: closed})); }
    catch { /* Tabs still work without storage. */ }
    try { this.onChange?.(this.snapshot()); } catch { /* Server sync must not block local project tabs. */ }
  }
  snapshot() { return {projects: this.projects.map(item => item.cwd), active: this.selected?.cwd || ""}; }
  activate(cwd) {
    // History snapshots from before project hydration can name an empty cwd.
    // Only closing/resetting projects may leave a workspace without a selection.
    this.selected = this.projects.find(item => item.cwd === cwd)
      || this.projects.find(item => item.cwd === this.selected?.cwd) || this.projects[0] || null;
    this.save();
  }
  reset() { this.projects = []; this.selected = null; this.closedByUser = true; this.save(); }
  close(cwd) {
    const index = this.projects.findIndex(item => item.cwd === cwd);
    this.projects = this.projects.filter(item => item.cwd !== cwd);
    if (this.selected?.cwd === cwd) this.selected = this.projects[Math.min(index, this.projects.length - 1)] || null;
    if (!this.projects.length) this.closedByUser = true;
    this.save();
  }
  // Opens each path. A project the server refuses is dropped; one it could not
  // be asked about keeps its saved record, so a restart never empties the tabs.
  async reopen(paths, saved) {
    const projects = new Map();
    let failure, unverified = false;
    for (const path of paths) {
      try {
        const folder = await this.api("workspaces/open", {path});
        projects.set(folder.cwd, folder);
      } catch (error) {
        failure = error;
        if (!WorkingFolders.refused(error) && saved.has(path)) { projects.set(path, saved.get(path)); unverified = true; }
      }
    }
    return {projects: [...projects.values()], failure, unverified};
  }
  async restore(fallback) {
    const active = this.selected?.cwd || (!this.hasSavedState ? fallback : "");
    const saved = new Map(this.projects.map(item => [item.cwd, item]));
    const paths = [...new Set([...saved.keys(), active].filter(Boolean))];
    // An absent workspace is different from a deliberately closed set of tabs.
    // Keep first-use recovery available until inventory or a user action supplies it.
    if (!paths.length) { this.projects = []; this.selected = null; return; }
    const {projects, failure, unverified} = await this.reopen(paths, saved);
    this.projects = projects;
    this.selected = projects.find(item => item.cwd === active) || projects[0] || null;
    // The saved snapshot already holds an unverified set; writing it again
    // would only publish projects the server has not confirmed.
    if (!unverified && (projects.length || !failure || saved.size)) this.save();
    if (failure) throw failure;
  }
  recoverFromThreads(threads) {
    // Historical execution folders never create top-level Projects.
    return false;
  }
  async replace(paths, active = "") {
    const previous = this.selected?.cwd || "";
    const {projects, failure} = await this.reopen([...new Set(paths.filter(Boolean))], new Map());
    // Nothing could be opened: the current selection stays, and nothing is saved.
    if (!projects.length && failure) throw failure;
    this.projects = []; this.selected = null;
    for (const folder of projects) this.adopt(folder);
    const available = new Set(this.projects.map(item => item.cwd));
    this.activate([previous, active, this.projects[0]?.cwd].find(path => available.has(path)) || "");
    if (failure) throw failure;
  }
}

class ProjectTabs {
  constructor({document, folders, onSwitch, onError, canSwitch = () => true, getLayout}) {
    Object.assign(this, {doc: document, folders, onSwitch, onError, canSwitch, getLayout});
    this.setupHeader();
    this.bindMobilePicker();
    document.addEventListener("keydown", event => {
      if (document.querySelector("dialog[open]") || event.target.closest("input, textarea, select, [contenteditable]")) return;
      const tabs = document.getElementById("view-tabs"), items = folders.projects;
      if (!items.length) return;
      const current = items.indexOf(folders.selected);
      const next = threadViews.shortcut(event, current, items.length, tabs.contains(event.target));
      if (next === null) return;
      event.preventDefault(); this.activate(items[next].cwd).catch(onError);
    });
  }
  setupHeader() {
    const header = this.doc.querySelector(".workspace-bar"), projects = this.doc.getElementById("project-navigation");
    const desktop = this.doc.defaultView?.matchMedia("(min-width: 721px)");
    if (!header || !projects || !desktop) return;
    // Keep one set of controls and restore their original positions on phones.
    const home = this.doc.createComment("project navigation position"); projects.before(home);
    const sync = () => {
      header.classList.toggle("header-tabs", desktop.matches);
      if (desktop.matches) header.insertBefore(projects, header.querySelector(".dispatcher-mobile-nav"));
      else home.after(projects);
    };
    desktop.addEventListener("change", sync); sync();
  }
  // Phones replace the tab strip with one project picker in the header.
  bindMobilePicker() {
    const picker = this.doc.getElementById("mobile-project"), close = this.doc.getElementById("mobile-close-project");
    if (picker) picker.onchange = () => {
      const cwd = picker.value;
      picker.value = this.folders.selected?.cwd || "";
      if (cwd === "__open__") this.doc.getElementById("open-project-tab")?.click();
      else if (cwd) this.activate(cwd).catch(this.onError);
    };
    if (close) close.onclick = () => {
      this.doc.getElementById("view-menu")?.removeAttribute("open");
      if (this.folders.selected) this.close(this.folders.selected.cwd).catch(this.onError);
    };
  }
  async close(cwd) {
    if (this.doc.querySelector?.("dialog[open]")) return;
    const active = this.folders.selected?.cwd === cwd;
    this.folders.close(cwd);
    if (active) await this.onSwitch();
    this.render();
  }
  // A project's badge counts what its overview shows under Attention: the rule its
  // group tabs use for the current layout (List, Focus or Atlas).
  counts(threads, project) {
    return threadViews.badges(threads.filter(t => inProject(t, project.id)), {}, {layout: this.getLayout?.(), workspace: project.cwd});
  }
  renderMobilePicker(threads, counted = new Map()) {
    const picker = this.doc.getElementById("mobile-project");
    if (!picker) return;
    picker.replaceChildren();
    let selectedCounts = {};
    for (const project of this.folders.projects) {
      const option = this.doc.createElement("option"), selected = project.cwd === this.folders.selected?.cwd;
      const counts = counted.get(project.cwd) || this.counts(threads, project);
      if (selected) selectedCounts = counts;
      option.value = project.cwd;
      option.textContent = (project.name || project.cwd.split("/").filter(Boolean).pop() || "/") + (selected ? "" :
        (counts.attention ? " · " + counts.attention + " need attention" : "") +
        (counts.active ? " · Working" : counts.completed ? " · New responses" : ""));
      picker.append(option);
    }
    const open = this.doc.createElement("option"); open.value = "__open__"; open.textContent = "Open project…";
    picker.append(open);
    picker.value = this.folders.selected?.cwd || "";
    const attention = this.doc.getElementById("mobile-project-attention"), activity = this.doc.getElementById("mobile-project-activity");
    for (const badge of [attention, this.doc.getElementById("sidebar-attention")]) {
      if (!badge) continue;
      badge.textContent = String(selectedCounts.attention || ""); badge.hidden = !selectedCounts.attention;
      badge.setAttribute("aria-label", (selectedCounts.attention || 0) + " need attention");
    }
    if (activity) {
      activity.hidden = !selectedCounts.action && !selectedCounts.active && !selectedCounts.completed;
      activity.className = selectedCounts.action ? "view-action" : selectedCounts.active ? "view-active" : "view-completed";
      activity.setAttribute("aria-label", selectedCounts.action ? "Action required" : selectedCounts.active ? "Active work" : "New responses");
    }
    const close = this.doc.getElementById("mobile-close-project");
    if (close) close.hidden = !this.folders.selected;
  }
  async activate(cwd) {
    if (this.doc.querySelector?.("dialog[open]")) return;
    this.folders.activate(cwd);
    const changing = this.onSwitch();
    this.render();
    const tab = this.doc.getElementById("view-tabs").querySelector('[aria-selected="true"]');
    tab?.focus({preventScroll: true});
    tab?.scrollIntoView({block: "nearest", inline: "nearest"});
    await changing;
  }
  render(threads = this.threads || []) {
    this.threads = threads;
    const tabs = this.doc.getElementById("view-tabs");
    // The counts are the cache key: the List rule also depends on pins, supervision and the time.
    const counted = new Map(this.folders.projects.map(project => [project.cwd, this.counts(threads, project)]));
    const signature = JSON.stringify([this.folders.projects, this.folders.selected?.cwd, [...counted]]);
    if (signature === this.signature) return;
    this.signature = signature;
    this.renderMobilePicker(threads, counted);
    const focused = tabs.contains(this.doc.activeElement) ? this.doc.activeElement?.dataset.projectCwd : null;
    tabs.replaceChildren();
    for (const project of this.folders.projects) {
      const wrapper = this.doc.createElement("div"); wrapper.className = "project-tab"; wrapper.setAttribute("role", "presentation");
      const tab = this.doc.createElement("button"), label = this.doc.createElement("span");
      const selected = project.cwd === this.folders.selected?.cwd;
      tab.type = "button"; tab.className = "view-tab"; tab.dataset.projectCwd = project.cwd;
      tab.setAttribute("role", "tab"); tab.setAttribute("aria-selected", String(selected));
      tab.setAttribute("aria-controls", "welcome"); tab.tabIndex = selected ? 0 : -1;
      tab.title = project.cwd;
      label.className = "view-tab-name"; label.textContent = project.name || project.cwd.split("/").filter(Boolean).pop() || "/";
      const icon = this.doc.createElement("span"); icon.className = "project-folder-icon";
      icon.setAttribute("aria-hidden", "true");
      icon.innerHTML = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"><path d="M2.5 5.5a1.5 1.5 0 0 1 1.5-1.5h4l2 2h6a1.5 1.5 0 0 1 1.5 1.5v7A1.5 1.5 0 0 1 16 16H4a1.5 1.5 0 0 1-1.5-1.5z"/></svg>';
      tab.append(icon, label);
      const counts = counted.get(project.cwd);
      if (counts.attention) {
        const badge = this.doc.createElement("span"); badge.className = "view-attention"; badge.textContent = String(counts.attention); tab.append(badge);
      }
      if (counts.action || counts.active || counts.completed) {
        const dot = this.doc.createElement("span"); dot.className = counts.action ? "view-action" : counts.active ? "view-active" : "view-completed";
        dot.setAttribute("aria-label", counts.action ? "Action required" : counts.active ? "Active work" : "New responses"); tab.append(dot);
      }
      tab.onclick = () => this.activate(project.cwd).catch(this.onError);
      const close = this.doc.createElement("button"); close.type = "button"; close.className = "project-tab-close"; close.textContent = "×";
      close.setAttribute("aria-label", "Close project " + project.cwd); close.title = "Close project tab; agents keep running";
      close.onclick = () => this.close(project.cwd).catch(this.onError);
      wrapper.append(tab, close); tabs.append(wrapper);
      if (focused === project.cwd) tab.focus({preventScroll: true});
    }
  }
}

// Strip shared directory components only from the visual qualifier. The
// full path remains the authoritative label and the host record is untouched.
function distinguishingDirectory(cwd, paths) {
  const others = paths.filter(path => path !== cwd).map(path => path.split("/"));
  if (!others.length) return "";
  const parts = cwd.split("/");
  let start = 0, end = parts.length;
  while (start < end && others.every(other => other[start] === parts[start])) start++;
  while (end > start && others.every(other => {
    const index = other.length - (parts.length - end) - 1;
    return index >= start && other[index] === parts[end - 1];
  })) end--;
  const directory = parts.slice(start, end).join("/");
  if (!directory) return cwd;
  // Keep the difference in view even when only two of several namesakes
  // share a long stem. Slice by code point so an abbreviation cannot split a surrogate pair.
  const letters = Array.from(directory);
  const differences = others.map(other => {
    const peer = Array.from(other.slice(start, other.length - (parts.length - end)).join("/"));
    let count = 0;
    while (count < letters.length && peer[count] === letters[count]) count++;
    return count;
  });
  if (letters.length <= 24) return directory;
  // Include the first difference with each peer. Separate clusters can
  // otherwise produce the same abbreviated ending (east/west in two regions).
  let excerpt = "", endShown = 0;
  for (const index of differences.sort((a, b) => a - b)) {
    if (index < endShown) continue;
    const offset = index - endShown > 16 ? index - 4 : endShown;
    if (offset > endShown) excerpt += "…";
    endShown = Math.min(index + 8, letters.length);
    excerpt += letters.slice(offset, endShown).join("");
  }
  return excerpt + (endShown < letters.length ? "…" : "");
}

class FolderPicker {
  constructor({document, folders, api, desktop, remote, onOpened, onError, onWorkingDirectory, getDraft, reportError, canSwitch = () => true,
      hostProjects = () => [], hasThreads = () => false}) {
    this.doc = document; this.$ = id => document.getElementById(id);
    Object.assign(this, {folders, api, desktop, remote, onOpened, onError, onWorkingDirectory, getDraft, reportError, canSwitch, hostProjects, hasThreads});
    this.$("open-folder").onclick = this.$("welcome-folder").onclick = () => this.choose().catch(onError);
    if (this.$("open-project-tab")) this.$("open-project-tab").onclick = () => this.choose().catch(onError);
    this.$("working-folder").onchange = async () => {
      const path = this.$("working-folder").value;
      if (!path) return;
      if (!this.canSwitch()) { this.render(); return; }
      try {
        if (path === "__choose_folder__") await this.choose();
        else { await folders.open(path); await onOpened(); }
      }
      catch (error) { onError(error); }
      finally { this.render(); }
    };
  }
  reportFailure(error, path, message) {
    if (!error?.alertRecorded) this.reportError?.({path, message, status: error?.status});
  }
  locationButton(path, current, select) {
    const button = this.doc.createElement("button"), name = this.doc.createElement("strong");
    const location = this.doc.createElement("span");
    button.type = "button";
    button.value = path;
    name.textContent = path.split("/").filter(Boolean).pop() || "/";
    location.textContent = path;
    button.append(name, location);
    if (path === current) {
      const marker = this.doc.createElement("small");
      marker.textContent = "Current";
      button.append(marker);
    }
    button.onclick = () => select(path);
    return button;
  }
  async browserChoice(working, current) {
    const dialog = this.$("folder-dialog"), input = this.$("folder-path"), submit = this.$("folder-submit");
    const error = this.$("folder-error"), preview = this.$("folder-preview"), choices = this.$("folder-choices");
    const locations = this.$("folder-locations"), status = this.$("folder-status");
    const route = working ? "workspaces/resolve" : "workspaces/open", action = submit.textContent;
    // Each opening owns its handlers. A close invalidates even an outstanding list request.
    let active = true, pending = null, chosen = null;
    const visible = () => active && dialog.open;
    const clearError = () => {
      error.hidden = true;
      error.textContent = "";
      input.removeAttribute("aria-invalid");
      input.removeAttribute("aria-describedby");
    };
    const showPath = () => {
      preview.hidden = !working || input.scrollWidth <= input.clientWidth;
      preview.textContent = preview.hidden ? "" : input.value;
    };
    const refresh = () => {
      submit.disabled = !!pending;
      submit.textContent = !working ? action : pending ? "Checking…" : error.hidden ? action : "Try again";
      for (const button of locations.children) button.setAttribute("aria-pressed", String(button.value === input.value));
      showPath();
    };
    input.oninput = () => {
      if (pending?.path !== input.value) pending = null;
      clearError();
      refresh();
    };
    const select = path => {
      input.value = path;
      input.oninput();
      input.focus();
      input.scrollIntoView?.({block: "nearest"});
    };
    this.$("folder-form").onsubmit = async event => {
      event.preventDefault();
      if (!visible() || pending) return;
      const request = {path: input.value};
      pending = request;
      clearError();
      refresh();
      try {
        const result = await this.api(route, request);
        if (!visible() || pending !== request) return;
        chosen = result;
        dialog.close();
      } catch (failure) {
        if (working) this.reportFailure(failure, route, "Could not check working folder.");
        if (!visible() || pending !== request) return;
        pending = null;
        error.textContent = working ? WorkingFolders.refused(failure)
          ? "Folder unavailable. Edit the path or select another folder."
          : "Couldn’t check this folder. Try again." : failure.message;
        error.hidden = false;
        input.setAttribute("aria-invalid", "true");
        input.setAttribute("aria-describedby", "folder-error");
        refresh();
        if (working) {
          input.focus();
          error.scrollIntoView?.({block: "nearest"});
        }
      }
    };
    dialog.dataset.mode = working ? "working" : "project";
    this.$("folder-label").textContent = working ? "Folder path on the host computer" : "Folder path";
    this.$("folder-suggestions").hidden = !working;
    if (working) input.removeAttribute("list");
    else input.setAttribute("list", "folder-choices");
    input.value = current;
    clearError();
    choices.replaceChildren();
    locations.replaceChildren();
    status.textContent = "Loading folders…";
    const closed = new Promise(resolve => dialog.addEventListener("close", resolve, {once: true}));
    dialog.showModal();
    this.$("folder-content").scrollTop = 0;
    input.focus();
    if (working && current) locations.append(this.locationButton(current, current, select));
    refresh();
    const view = this.doc.defaultView;
    const observer = working && view?.ResizeObserver ? new view.ResizeObserver(showPath) : null;
    observer?.observe(input);
    // Tablets can show the keyboard outside the mobile chat layout.
    const viewport = working ? view?.visualViewport : null;
    const position = () => {
      if (viewport?.scale !== 1) return;
      dialog.style.setProperty("--folder-height", viewport.height + "px");
      dialog.style.setProperty("--folder-top", viewport.offsetTop + "px");
    };
    position();
    viewport?.addEventListener("resize", position);
    viewport?.addEventListener("scroll", position);
    this.api("workspaces").then(result => {
      if (!visible()) return;
      const paths = result.data.map(item => item.cwd);
      if (!working) return choices.replaceChildren(...paths.map(path => new Option(path, path)));
      // Append without replacing a focused Current button.
      const suggestions = new Set(paths.filter(path => path && path !== current));
      locations.append(...Array.from(suggestions, path => this.locationButton(path, current, select)));
      refresh();
      status.textContent = suggestions.size ? "" : "No other suggestions. Enter a folder path above.";
    }).catch(failure => {
      if (!working) return;
      this.reportFailure(failure, "workspaces", "Could not load suggested folders.");
      if (visible()) status.textContent = "Suggestions unavailable. Enter a folder path above.";
    });
    await closed;
    active = false;
    input.oninput = null;
    this.$("folder-form").onsubmit = null;
    observer?.disconnect();
    viewport?.removeEventListener("resize", position);
    viewport?.removeEventListener("scroll", position);
    return chosen;
  }
  render(context = this.context, onboarding = this.onboarding) {
    this.context = context; this.onboarding = onboarding;
    const current = context?.cwd || this.folders.selected?.cwd || "";
    const select = this.$("working-folder");
    const choices = [...new Set([current, ...this.folders.recent()].filter(Boolean))];
    const signature = JSON.stringify(choices);
    if (this.signature !== signature) {
      this.signature = signature;
      const placeholder = new Option("No folder selected", "");
      placeholder.disabled = true;
      select.replaceChildren(placeholder, new Option("Choose a folder…", "__choose_folder__"), ...choices.map(path =>
        new Option((path.split("/").filter(Boolean).pop() || "/") + " — " + path, path)));
    }
    select.value = current; select.title = current || "Choose where new sessions will work";
    const welcome = this.$("folder-welcome");
    welcome.hidden = !onboarding || !!current;
    if (!welcome.hidden) this.renderWelcome();
  }
  // First use explains what a project is. A workspace that already has projects
  // or conversations offers its projects instead.
  renderWelcome() {
    const hosts = (this.hostProjects() || []).filter(project => project.default_cwd || project.cwd).slice(0, FolderPicker.WELCOME_PROJECTS);
    const established = hosts.length > 0 || !!this.hasThreads();
    const signature = JSON.stringify([established, hosts.map(project => [project.id, project.name, project.default_cwd || project.cwd])]);
    if (signature === this.welcomeSignature) return;
    this.welcomeSignature = signature;
    const title = this.$("folder-welcome-title"), description = this.$("folder-welcome-description");
    const list = this.$("folder-welcome-projects"), open = this.$("welcome-folder");
    if (title) title.textContent = hosts.length ? "Choose a project" : established ? "No project is open" : "Open a project to get started";
    if (description) description.hidden = established;
    if (open) {
      open.textContent = hosts.length ? "Open another folder…" : "Open project…";
      open.className = hosts.length ? "quiet" : "primary";
    }
    if (!list) return;
    list.hidden = !hosts.length;
    const choices = hosts.map(project => {
      const cwd = project.default_cwd || project.cwd;
      return {project, cwd, label: project.name || cwd.split("/").filter(Boolean).pop() || "/"};
    });
    list.replaceChildren(...choices.map(({project, cwd, label}) => {
      const button = this.doc.createElement("button"), name = this.doc.createElement("span"), path = this.doc.createElement("span");
      button.type = "button"; button.className = "folder-welcome-project"; button.title = cwd;
      name.className = "folder-welcome-project-name"; name.textContent = label;
      const paths = choices.filter(choice => choice.label === label).map(choice => choice.cwd);
      const directory = distinguishingDirectory(cwd, paths);
      if (directory) {
        const qualifier = this.doc.createElement("span");
        qualifier.className = "folder-welcome-directory";
        qualifier.setAttribute("aria-hidden", "true");
        qualifier.textContent = directory;
        name.append(qualifier);
      }
      path.className = "folder-welcome-project-path"; path.textContent = cwd;
      const icon = this.doc.createElement("span");
      icon.className = "folder-welcome-icon";
      icon.setAttribute("aria-hidden", "true");
      icon.innerHTML = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"><path d="M2 6V5a1 1 0 0 1 1-1h5l2 2h7a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1H3a1 1 0 0 1-1-1V6Z"/><path d="M2 8.5h16"/></svg>';
      button.append(icon, name, path);
      button.onclick = () => this.openHostProject(project).catch(this.onError);
      return button;
    }));
  }
  async openHostProject(project) {
    if (this.pending || !this.canSwitch()) return;
    this.folders.adopt({...project, cwd: project.default_cwd || project.cwd});
    await this.onOpened();
    this.render();
  }
  async choose({navigate = true, workingDirectory = false, initialPath = ""} = {}) {
    if (this.pending || !this.canSwitch()) return false;
    this.pending = true;
    const draft = workingDirectory && this.getDraft?.();
    const heading = this.$("folder-title");
    if (heading) heading.textContent = workingDirectory ? "Working folder" : "Open project";
    const description = this.$("folder-description");
    if (description) description.textContent = workingDirectory ? "This conversation will run here. Your project and draft stay the same."
      : this.remote ? "Choose a folder on the computer running Ribbon Field." : "Choose the directory for this project.";
    const submit = this.$("folder-submit");
    if (submit) submit.textContent = workingDirectory ? "Use folder" : "Open project";
    try {
      let chosen;
      if (this.desktop?.chooseFolder) {
        const path = await this.desktop.chooseFolder();
        if (path) chosen = await this.api(workingDirectory ? "workspaces/resolve" : "workspaces/open", {path});
      } else {
        chosen = await this.browserChoice(workingDirectory, initialPath || this.folders.selected?.cwd || "");
      }
      if (chosen && workingDirectory) {
        if (draft !== this.getDraft?.() || draft?.createdId) return false;
        await this.onWorkingDirectory(chosen.cwd);
        return true;
      }
      if (chosen) {
        const target = this.$("project-target-dialog");
        let destination = "tab";
        if (navigate && this.folders.projects.length && target?.showModal) {
          this.$("project-target-path").textContent = chosen.cwd;
          target.returnValue = "cancel";
          const closed = new Promise(resolve => target.addEventListener("close", resolve, {once: true}));
          target.showModal(); await closed; destination = target.returnValue;
        }
        if (destination === "window") {
          const url = "/?directory=" + encodeURIComponent(chosen.cwd) + "&new_project=1";
          if (this.desktop?.newWindow) await this.desktop.newWindow(url);
          else if (!this.doc.defaultView.open(url, "_blank", "popup")) throw new Error("Allow a new window to open this project.");
          return false;
        }
        if (destination !== "tab") return false;
        this.folders.adopt(chosen);
        await this.onOpened();
      }
      return !!chosen;
    } finally { this.pending = false; this.render(); }
  }
}

// Projects the welcome offers before "Open another folder…".
FolderPicker.WELCOME_PROJECTS = 8;

if (typeof module !== "undefined") module.exports = {WorkingFolders, ProjectTabs, FolderPicker, newThreadContext, inProject, inDirectory};
