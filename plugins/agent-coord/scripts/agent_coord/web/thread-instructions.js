"use strict";

// Thread instructions: optional system instructions and a provider primary
// agent chosen in New Session, fixed once the thread is created.
class ThreadInstructions {
  static MAXIMUM_BYTES = 32768;
  static PROVIDERS = {codex: "Codex", claude: "Claude Code", antigravity: "Google Antigravity", kimi: "Kimi Code", muse: "Muse Code"};

  constructor({document: doc = document, api, onNewThread, reportError}) {
    this.doc = doc; this.api = api; this.onNewThread = onNewThread;
    this.reportError = reportError;
    this.catalogs = new Map();
    this.lookups = new Map();
  }

  static normalized(binding) {
    const value = binding?.system_instructions;
    const text = typeof value === "string" ? value.trim() : value?.verbatim;
    const agent = typeof binding?.primary_agent === "string" ? binding.primary_agent.trim() : "";
    const result = {};
    if (typeof text === "string" && text.trim())
      result.system_instructions = typeof value === "string" ? text : {verbatim: text};
    if (agent) result.primary_agent = agent;
    return result;
  }
  static bytes(text) { return new TextEncoder().encode(text?.verbatim ?? text ?? "").length; }
  static provider(client) { return ThreadInstructions.PROVIDERS[client] || client; }

  // Trigger text beside Folder in New Session.
  static label(binding, problem) {
    if (problem) return "Instructions unavailable";
    const {system_instructions: text, primary_agent: agent} = ThreadInstructions.normalized(binding);
    if (agent && text) return agent + " + instructions";
    if (agent) return "Agent: " + agent;
    if (text) return "Custom instructions";
    return "Instructions…";
  }
  // Conversation metadata for a bound thread.
  static pinnedLabel(summary) {
    if (!summary) return "";
    if (summary.primary_agent && summary.has_system_instructions) return summary.primary_agent + " + instructions";
    if (summary.primary_agent) return "Agent: " + summary.primary_agent;
    return "Custom instructions";
  }

  async roles(client, cwd, {refresh = false} = {}) {
    const key = client + "\n" + (cwd || "");
    const cached = this.catalogs.get(key);
    if (!refresh && cached && Date.now() - cached.at < 30000) return cached.value;
    const request = this.api("roles?client=" + encodeURIComponent(client) + (cwd ? "&cwd=" + encodeURIComponent(cwd) : ""));
    this.lookups.set(key, request);
    try {
      const value = await request;
      if (typeof value?.supports_system_instructions !== "boolean") throw new Error("Update Ribbon Field to use thread instructions.");
      if (this.lookups.get(key) === request) this.catalogs.set(key, {at: Date.now(), value});
      return value;
    } finally {
      if (this.lookups.get(key) === request) this.lookups.delete(key);
    }
  }

  // Returns a sentence explaining why the draft's selection cannot be used, or null.
  static problem(binding, roles) {
    const {system_instructions: text, primary_agent: agent} = ThreadInstructions.normalized(binding);
    if (!roles || !text && !agent) return null;
    const provider = ThreadInstructions.provider(roles.client);
    if (text && !roles.supports_system_instructions)
      return provider + " can't use thread instructions. Choose another provider or clear the instructions.";
    if (text?.verbatim && !roles.supports_verbatim_instructions)
      return "Apply the Ribbon Field backend update to use instruction files.";
    if (agent && !roles.supports_primary_agent)
      return provider + " can't use a primary agent. Choose another provider or clear the agent.";
    if (agent && !roles.primary_agents.some(item => item.name === agent))
      return "No agent named " + agent + " is available in this folder. Choose another agent or clear it.";
    if (text && ThreadInstructions.bytes(text) > roles.maximum_bytes)
      return "The instructions are too long. Keep them under " + roles.maximum_bytes.toLocaleString() + " bytes.";
    return null;
  }

  async check(draft) {
    const binding = ThreadInstructions.normalized(draft?.binding);
    if (!binding.system_instructions && !binding.primary_agent) return null;
    const roles = await this.roles(draft.session.client || "codex", draft.session.cwd);
    return ThreadInstructions.problem(binding, roles);
  }

  node(tag, text, className) {
    const element = this.doc.createElement(tag);
    if (text) element.textContent = text;
    if (className) element.className = className;
    return element;
  }

  dialog() {
    this.element?.close();
    this.element?.remove();
    const dialog = this.node("dialog", "", "thread-instructions-dialog");
    dialog.setAttribute("aria-labelledby", "thread-instructions-title");
    dialog.addEventListener("close", () => { dialog.remove(); if (this.element === dialog) this.element = null; });
    this.doc.body.append(dialog);
    this.element = dialog;
    return dialog;
  }

  rules(roles) {
    const section = this.node("details", "", "thread-instructions-rules");
    const heading = this.node("summary", "Folder rules");
    const provider = ThreadInstructions.provider(roles.client);
    const files = roles.rule_files || [];
    section.append(heading, this.node("p", files.length
      ? provider + " reads these files separately."
      : "No rule files for " + provider + " in this folder.", "muted"));
    if (files.length) {
      const list = this.node("ul");
      for (const file of files.slice(0, 20)) list.append(this.node("li", file.path));
      if (files.length > 20) list.append(this.node("li", "and " + (files.length - 20) + " more", "muted"));
      section.append(list);
    }
    return section;
  }

  async readFile(source, limit, {followLink = false} = {}) {
    const tooLarge = "File too large. Choose a file of " + limit.toLocaleString() + " bytes or less.";
    const notText = "Choose a UTF-8 text file.";
    let content;
    if (typeof source === "string") {
      const slash = source.lastIndexOf("/");
      if (!source.startsWith("/") || slash === source.length - 1)
        throw new Error("Enter a full Mac file path starting with /.");
      // Use the same authenticated, workspace-scoped read as a file mention.
      const preview = await this.api("files/preview", {root: source.slice(0, slash) || "/", path: source.slice(slash + 1),
        ...(followLink && {follow_link: true})});
      if (preview.truncated || preview.size > limit) throw new Error(tooLarge);
      if (preview.binary || typeof preview.text !== "string") throw new Error(notText);
      content = preview.text;
    } else {
      if (source.size > limit) throw new Error(tooLarge);
      const bytes = await source.arrayBuffer();
      try {
        content = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(bytes);
      } catch {
        throw new Error(notText);
      }
    }
    if (ThreadInstructions.bytes(content) > limit) throw new Error(tooLarge);
    if (/[\x00-\x08\x0b\x0e-\x1f\x7f]/.test(content)) throw new Error(notText);
    if (!content.trim()) throw new Error("This file is empty. Choose a file with instructions.");
    return content;
  }

  // Editable dialog for a New Session draft. Resolves after Save, Clear or Cancel.
  async edit(draft, {onSave, isCurrent = () => true, trigger} = {}) {
    const client = draft.session.client || "codex";
    const {cwd} = draft.session;
    if (this.element?.open) return null;
    const request = Symbol();
    this.editRequest = request;
    const valid = () => this.editRequest === request && isCurrent() && !draft.createdId &&
      (draft.session.client || "codex") === client && draft.session.cwd === cwd;
    let roles;
    try {
      roles = await this.roles(client, cwd, {refresh: true});
    } catch (error) {
      if (!valid()) return null;
      throw error;
    }
    if (!valid()) return null;
    const current = ThreadInstructions.normalized(draft.binding);
    const dialog = this.dialog();
    dialog.classList.add("instruction-editor");
    const form = this.node("form");
    const content = this.node("div", "", "instruction-fields");
    const title = this.node("h2", "Thread instructions");
    title.id = "thread-instructions-title";
    content.append(title);

    const agentField = this.node("div", "", "instruction-agent");
    const detail = this.node("p", "", "muted");
    detail.id = "instruction-agent-detail";
    const unassigned = !roles.primary_agents.length && !current.primary_agent ? "No agents found" : "No agent";
    const agentError = this.node("p", "", "instruction-error");
    agentError.id = "instruction-agent-error";

    let retainedAgent = current.primary_agent;
    const remove = this.node("button", "Remove agent", "quiet");
    remove.type = "button";
    let agent = null, missingAgent = null;
    if (roles.supports_primary_agent) {
      const label = this.node("label", "Agent");
      agent = this.node("select");
      const scopeLabel = item => item.scope === "personal" ? "Personal" : item.scope === "project" ? "Project" : "";
      agent.append(new Option(unassigned, ""));
      for (const item of roles.primary_agents) {
        const scope = scopeLabel(item);
        const option = new Option(scope ? item.name + " — " + scope : item.name, item.name);
        if (item.description) option.title = item.description;
        agent.append(option);
      }
      if (current.primary_agent && !roles.primary_agents.some(item => item.name === current.primary_agent)) {
        missingAgent = current.primary_agent;
        agent.append(new Option(missingAgent + " (not found)", missingAgent));
      }
      agent.value = current.primary_agent || "";
      // The native select owns interaction and speech. Its visual value can wrap.
      const picker = this.node("span", "", "instruction-agent-picker");
      const identity = this.node("span", "", "instruction-agent-identity");
      identity.setAttribute("aria-hidden", "true");
      const name = this.node("bdi");
      const source = this.node("span", "", "muted");
      identity.append(name, source);
      picker.append(agent, identity);
      label.append(picker);
      agentField.append(label, detail);
      const showSelection = () => {
        const item = roles.primary_agents.find(entry => entry.name === agent.value);
        const empty = !roles.primary_agents.length && !agent.value;
        name.textContent = agent.value || unassigned;
        source.textContent = item ? scopeLabel(item) : agent.value ? "Not found" : "";
        detail.textContent = empty ? roles.primary_agent_note + " Reopen Thread instructions after adding an agent."
          : item?.description || "";
        detail.hidden = !detail.textContent;
      };
      showSelection();
      agent.addEventListener("input", showSelection);
      agent.addEventListener("change", () => { showSelection(); validate(); });
    } else if (retainedAgent) {
      agentField.append(this.node("strong", "Agent"), this.node("p", retainedAgent), remove);
      remove.setAttribute("aria-describedby", agentError.id);
    }
    if (agent || retainedAgent) {
      agentField.append(agentError);
      content.append(agentField);
    }
    const field = this.node("label", "System instructions");
    const text = this.node("textarea");
    text.id = "instruction-content";
    field.htmlFor = text.id;
    text.rows = 6;
    text.placeholder = roles.supports_system_instructions ? "For example, check each claim against its source." : "";
    // Textareas normalize CR and CRLF to LF. Retain the source until edited.
    let verbatim = current.system_instructions?.verbatim;
    text.value = verbatim ?? current.system_instructions ?? "";
    text.disabled = !roles.supports_system_instructions && !text.value;
    const hint = this.node("p", roles.summary, "muted");
    hint.id = "instruction-provider";
    const count = this.node("span", "", "thread-instructions-count muted");
    count.setAttribute("role", "status");
    const error = this.node("p", "", "instruction-error");
    error.id = "instruction-text-error";

    const feedback = this.node("div", "", "instruction-feedback");
    feedback.append(error, count);
    const editor = this.node("div", "", "instruction-text");
    editor.append(field);
    const files = this.node("div", "", "instruction-files");
    const picker = this.node("input");
    picker.type = "file";
    picker.hidden = true;
    const choose = this.node("button", "Choose file…");
    choose.type = "button";
    const path = this.node("input");
    path.id = "instruction-file-path";
    path.type = "text";
    path.placeholder = "Paste a Mac file path";
    path.setAttribute("aria-label", "Mac file path");
    path.autocomplete = "off";
    path.autocapitalize = "none";
    path.spellcheck = false;
    const load = this.node("button", "Load");
    load.type = "button";
    const fileError = this.node("p", "", "instruction-error");
    fileError.id = "instruction-file-error";
    fileError.setAttribute("role", "alert");
    fileError.hidden = true;
    files.append(choose, picker, path, load);
    if (roles.supports_verbatim_instructions) editor.append(files, fileError);
    editor.append(text, feedback, hint);
    content.append(editor, this.rules(roles));

    const footer = this.node("footer");
    const note = this.node("p", agent
      ? "Save updates the draft. The agent and instructions lock when the thread starts."
      : "Save updates the draft. Instructions lock when the thread starts.");
    note.id = "instruction-commitment";
    const actions = this.node("div", "", "dialog-actions");
    const clear = this.node("button", "Clear", "quiet thread-instructions-clear"); clear.type = "button";
    const cancel = this.node("button", "Cancel", "quiet"); cancel.type = "button";
    const save = this.node("button", "Save", "primary"); save.type = "submit";
    const clearScope = this.node("span");
    clearScope.id = "instruction-clear-scope";
    clearScope.hidden = true;
    clear.setAttribute("aria-describedby", clearScope.id);
    // Touch browsers can dispatch a tap without matching :active during the press.
    clear.addEventListener("pointerdown", event => {
      if (event.pointerType === "touch" && event.isPrimary && !clear.disabled)
        clear.classList.add("touch-pressed");
    });
    for (const type of ["pointerup", "pointercancel", "lostpointercapture"])
      clear.addEventListener(type, () => clear.classList.remove("touch-pressed"));
    actions.append(clear, cancel, save);
    footer.append(note, actions, clearScope);
    form.append(content, footer);
    dialog.append(form);

    const provider = ThreadInstructions.provider(client);
    const reported = new Set();
    const showError = (notice, control, message, reason) => {
      notice.hidden = !message;
      if (notice.textContent !== message) notice.textContent = message;
      if (message) {
        control?.setAttribute("aria-invalid", "true");
        if (!reported.has(reason)) {
          reported.add(reason);
          this.reportError?.({name: "ValidationError", message: "Edit thread instructions: " + reason});
        }
      } else control?.removeAttribute("aria-invalid");
    };
    let reading = false;
    const validate = () => {
      const instructions = verbatim === undefined ? text.value : {verbatim};
      const binding = ThreadInstructions.normalized({system_instructions: instructions, primary_agent: agent ? agent.value : retainedAgent});
      const bytes = ThreadInstructions.bytes(binding.system_instructions);
      const excess = bytes - roles.maximum_bytes;
      count.hidden = bytes < roles.maximum_bytes * 0.8;
      count.textContent = count.hidden ? "" : bytes.toLocaleString() + " of " + roles.maximum_bytes.toLocaleString() + " bytes";
      count.classList.toggle("over-limit", excess > 0);
      const missing = agent && binding.primary_agent && binding.primary_agent === missingAgent;
      const unsupported = !agent && retainedAgent;
      showError(agentError, agent, unsupported ? provider + " can’t use this agent. Removing it keeps your instructions."
        : missing ? "Unavailable in this folder. To save, choose " +
          (roles.primary_agents.length ? "another agent or " : "") + unassigned + " to keep just the instructions." : "",
        unsupported ? "unsupported agent" : "missing agent");
      if (agent) {
        if (missing) agent.setAttribute("aria-describedby", agentError.id);
        else if (!detail.hidden) agent.setAttribute("aria-describedby", detail.id);
        else agent.removeAttribute("aria-describedby");
      }
      const incompatible = binding.system_instructions && !roles.supports_system_instructions;
      showError(error, text, incompatible ? provider + " can’t use these instructions. Delete the text or switch providers."
        : excess > 0 ? "Remove " + excess.toLocaleString() + (excess === 1 ? " byte." : " bytes.") : "",
        incompatible ? "unsupported instructions" : "byte limit exceeded");
      // Keep one alert region attached to the first blocking field.
      const alert = agentError.hidden ? error : agentError;
      if (alert.getAttribute("role") !== "alert") {
        (agentError.hidden ? agentError : error).removeAttribute("role");
        alert.setAttribute("role", "alert");
      }
      hint.hidden = !!incompatible;
      text.setAttribute("aria-describedby", error.hidden ? hint.id : error.id);
      // Clear also removes saved draft settings that were deselected in this editor.
      const hasAgent = binding.primary_agent || current.primary_agent;
      const hasText = binding.system_instructions || current.system_instructions;
      clear.disabled = reading || (!hasAgent && !hasText);
      const removed = hasAgent && hasText ? "the agent and instructions" : hasAgent ? "the agent" : "instructions";
      const description = clear.disabled ? "" : "Remove " + removed + " from this draft. Keep the message.";
      if (clear.title !== description) {
        clear.title = description;
        clearScope.textContent = description;
      }
      const blockers = [agentError, error].filter(notice => !notice.hidden);
      const saveDescription = [...blockers, note].map(node => node.id).join(" ");
      if (save.getAttribute("aria-describedby") !== saveDescription)
        save.setAttribute("aria-describedby", saveDescription);
      const pendingPath = !!path.value?.trim();
      load.disabled = reading || !pendingPath;
      save.disabled = reading || blockers.length > 0;
      return binding;
    };

    const dismissFileError = () => {
      fileError.hidden = true;
      path.removeAttribute("aria-invalid");
      path.removeAttribute("aria-describedby");
    };
    const importFile = async source => {
      if (reading || !source) return;
      dismissFileError();
      reading = true;
      text.readOnly = choose.disabled = path.disabled = true;
      const fromMac = typeof source === "string";
      const button = fromMac ? load : choose;
      const label = button.textContent;
      button.textContent = "Loading…";
      validate();
      try {
        const content = await this.readFile(source, roles.maximum_bytes,
          {followLink: roles.supports_linked_instruction_files === true});
        if (!dialog.open || !valid()) return;
        verbatim = content;
        text.value = content;
        text.scrollTop = 0;
        path.value = "";
      } catch (failure) {
        if (!dialog.open || !valid()) return;
        const message = failure.name === "Error" ? failure.message : "Could not read this file. Choose another file.";
        showError(fileError, fromMac ? path : null, message, "file import failed");
        if (fromMac) path.setAttribute("aria-describedby", fileError.id);
      } finally {
        reading = false;
        text.readOnly = choose.disabled = path.disabled = false;
        button.textContent = label;
        validate();
        if (dialog.open && valid()) {
          if (fileError.hidden) text.scrollIntoView({block: "nearest"});
          else (fromMac ? path : choose).focus();
        }
      }
    };
    choose.onclick = () => { picker.value = ""; picker.click(); };
    picker.onchange = () => importFile(picker.files[0]);
    load.onclick = () => importFile(path.value.trim());
    path.oninput = () => { dismissFileError(); validate(); };
    path.onkeydown = event => {
      if (event.key === "Enter" && !event.isComposing) {
        event.preventDefault();
        load.click();
      }
    };
    remove.onclick = () => {
      retainedAgent = null;
      agentField.hidden = true;
      validate();
      (text.disabled ? cancel : text).focus();
    };
    const view = this.doc.defaultView;
    text.addEventListener("input", () => {
      if (verbatim !== undefined) verbatim = text.value;
      dismissFileError();
      const wasValid = error.hidden;
      validate();
      if (wasValid && !error.hidden) feedback.scrollIntoView({block: "nearest"});
    });
    validate();

    // Keep the action row stationary as validation and the byte count appear.
    // The fields already scroll, and the viewport still caps the form height.
    const sizeForm = () => {
      if (!dialog.open || !view) return;
      form.style.removeProperty("--instruction-form-height");
      form.style.setProperty("--instruction-form-height", form.getBoundingClientRect().height + "px");
    };
    const viewport = view?.visualViewport;
    const position = event => {
      if (viewport?.scale !== 1) return;
      dialog.style.setProperty("--instruction-height", viewport.height + "px");
      dialog.style.setProperty("--instruction-top", viewport.offsetTop + "px");
      if (event?.type === "resize") sizeForm();
      if (event?.type === "resize" && content.contains(this.doc.activeElement))
        this.doc.activeElement.scrollIntoView({block: "nearest"});
    };
    position();
    viewport?.addEventListener("resize", position);
    viewport?.addEventListener("scroll", position);
    return new Promise(resolve => {
      let result = null;
      dialog.addEventListener("close", () => {
        viewport?.removeEventListener("resize", position);
        viewport?.removeEventListener("scroll", position);
        if (!this.element && isCurrent()) trigger?.focus({preventScroll: true});
        resolve(result);
      }, {once: true});
      const commit = binding => {
        if (valid() && dialog.open) {
          result = binding;
          onSave?.(binding);
        }
        dialog.close();
      };
      cancel.onclick = () => dialog.close();
      clear.onclick = () => commit({});
      form.onsubmit = async event => {
        event.preventDefault();
        // A pasted path is a choice of file, so Save reads it first.
        if (path.value?.trim()) {
          await importFile(path.value.trim());
          if (path.value.trim()) return;
        }
        const binding = validate();
        if (!save.disabled) commit(binding);
      };
      const focus = !agentError.hidden ? agent || remove : text.disabled ? cancel : text;
      focus.autofocus = true;
      dialog.showModal();
      sizeForm();
      focus.focus();
    });
  }

  // Read-only inspection of a bound thread's pinned selection.
  async inspect(threadId, client, current = () => true) {
    // A second activation or a change of modal (including dismissal of the
    // parent sheet) supersedes this read, even if its response comes last.
    this.inspection?.abort();
    const request = new AbortController();
    this.inspection = request;
    const valid = () => !request.signal.aborted && current();
    const invalidate = event => {
      if (event.key === "Escape" || event.target.closest?.("dialog")) request.abort();
    };
    for (const type of ["beforetoggle", "keydown", "focusin"])
      this.doc.addEventListener(type, invalidate, {capture: true, signal: request.signal});
    let detail;
    try {
      detail = await this.api("sessions/" + encodeURIComponent(threadId) + "?limit=1", undefined,
        {headers: {"X-Agent-Coord-History-View": "recent"}});
      if (!valid()) return;
    } catch (error) {
      if (valid()) throw error;
      return;
    } finally {
      request.abort();
      if (this.inspection === request) this.inspection = null;
    }
    const binding = detail?.session?.instruction_binding;
    if (!binding) throw new Error("This thread has no custom instructions.");
    const dialog = this.dialog();
    dialog.classList.add("instruction-viewer");
    const form = this.node("form");
    form.method = "dialog";
    const title = this.node("h2", "Thread instructions");
    title.id = "thread-instructions-title";
    const note = this.node("p", "Fixed in this thread. Editable in a new draft.", "muted");
    note.id = "instruction-viewer-note";
    dialog.setAttribute("aria-describedby", note.id);
    const header = this.node("header");
    header.append(title, note);
    const agent = this.node("div", "", "thread-instructions-agent");
    agent.setAttribute("role", "group");
    agent.setAttribute("aria-label", binding.primary_agent ? "Agent" : "No agent");
    const agentLabel = this.node("span", "Agent");
    agent.append(agentLabel,
      this.node(binding.primary_agent ? "strong" : "span", binding.primary_agent || "No agent"));
    const heading = this.node("h3", "System instructions");
    heading.id = "thread-instructions-text-title";
    const status = this.node("span", binding.has_system_instructions ? "" : "Not set");
    const row = this.node("div", "", "thread-instructions-heading");
    row.append(heading, status);
    const both = binding.primary_agent && binding.has_system_instructions;
    form.append(header);
    (both ? header : form).append(agent);
    form.append(row);
    if (!binding.primary_agent && binding.has_system_instructions) {
      const landscape = this.doc.defaultView.matchMedia("(orientation: landscape) and (max-height: 480px)");
      const placeAgent = () => {
        dialog.classList.toggle("compact-instructions", landscape.matches);
        if (landscape.matches) {
          agentLabel.remove();
          header.append(agent);
        } else {
          agent.prepend(agentLabel);
          row.before(agent);
        }
      };
      placeAgent();
      landscape.addEventListener("change", placeAgent);
      dialog.addEventListener("close", () => landscape.removeEventListener("change", placeAgent));
    }
    if (binding.has_system_instructions) {
      const text = this.node("pre", binding.system_instructions, "thread-instructions-text");
      // Use a fixed measure for tab stops and leading runs of spaces.
      if (/\t|^ {2,}\S/m.test(binding.system_instructions)) text.classList.add("indented");
      text.tabIndex = 0;
      text.setAttribute("role", "region");
      text.setAttribute("aria-labelledby", heading.id);
      form.append(text);
      const position = () => {
        const range = text.scrollHeight - text.clientHeight;
        status.textContent = range <= 1 ? "" : text.scrollTop <= 0 ? "Scroll for more" :
          text.scrollTop >= range - 1 ? "End" : Math.floor(100 * text.scrollTop / range) + "% scrolled";
      };
      text.addEventListener("scroll", position);
      const observer = new ResizeObserver(position);
      observer.observe(text);
      dialog.addEventListener("close", () => observer.disconnect());
    }
    const actions = this.node("div", "", "dialog-actions");
    const close = this.node("button", "Close", "quiet"); close.value = "close"; close.autofocus = true;
    const reuse = both ? "agent and instructions" : binding.primary_agent ? "agent" : "instructions";
    const settings = both ? "agent and system instructions" : binding.primary_agent ? "agent" : "system instructions";
    const again = this.node("button", "New draft with " + reuse, "primary");
    again.type = "button";
    again.setAttribute("aria-description", "Opens an unsent draft with the same " + settings + ".");
    again.onclick = () => {
      dialog.close();
      const copy = {...binding};
      if (binding.has_system_instructions && binding.system_instructions !== binding.system_instructions.trim().replace(/\r\n/g, "\n"))
        copy.system_instructions = {verbatim: binding.system_instructions};
      this.onNewThread?.({client, binding: ThreadInstructions.normalized(copy)});
    };
    actions.append(close, again);
    form.append(actions);
    dialog.append(form);
    if (both) {
      // Measure only the fixed rows. The reading region can then round its
      // available height to whole lines without resizing anything we observe.
      const heights = new Map();
      const layout = new ResizeObserver(entries => {
        for (const entry of entries)
          heights.set(entry.target, entry.borderBoxSize?.[0]?.blockSize ?? entry.target.offsetHeight);
        const height = [...heights.values()].reduce((sum, size) => sum + size, 0);
        form.style.setProperty("--instruction-fixed-height", height + "px");
      });
      for (const element of [header, row, actions]) layout.observe(element, {box: "border-box"});
      dialog.addEventListener("close", () => layout.disconnect());
    }
    dialog.showModal();
    close.focus();
  }
}
globalThis.ThreadInstructions = ThreadInstructions;
if (typeof module !== "undefined") module.exports = ThreadInstructions;
