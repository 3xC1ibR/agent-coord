"use strict";

// Thread instructions: optional system instructions and a provider primary
// agent chosen in New Session, fixed once the thread is created.
class ThreadInstructions {
  static MAXIMUM_BYTES = 32768;
  static PROVIDERS = {codex: "Codex", claude: "Claude Code", antigravity: "Google Antigravity", kimi: "Kimi Code", muse: "Muse Code"};

  constructor({document: doc = document, api, onNewThread}) {
    this.doc = doc; this.api = api; this.onNewThread = onNewThread;
    this.catalogs = new Map();
  }

  static normalized(binding) {
    const text = typeof binding?.system_instructions === "string" ? binding.system_instructions.trim() : "";
    const agent = typeof binding?.primary_agent === "string" ? binding.primary_agent.trim() : "";
    const result = {};
    if (text) result.system_instructions = text;
    if (agent) result.primary_agent = agent;
    return result;
  }
  static bytes(text) { return new TextEncoder().encode(text || "").length; }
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
    const value = await this.api("roles?client=" + encodeURIComponent(client) + (cwd ? "&cwd=" + encodeURIComponent(cwd) : ""));
    if (typeof value?.supports_system_instructions !== "boolean") throw new Error("Update Ribbon Field to use thread instructions.");
    this.catalogs.set(key, {at: Date.now(), value});
    return value;
  }

  // Returns a sentence explaining why the draft's selection cannot be used, or null.
  static problem(binding, roles) {
    const {system_instructions: text, primary_agent: agent} = ThreadInstructions.normalized(binding);
    if (!roles || !text && !agent) return null;
    const provider = ThreadInstructions.provider(roles.client);
    if (text && !roles.supports_system_instructions)
      return provider + " can't use thread instructions. Choose another provider or clear the instructions.";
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
    this.element?.remove();
    const dialog = this.node("dialog", "", "thread-instructions-dialog");
    dialog.setAttribute("aria-labelledby", "thread-instructions-title");
    dialog.addEventListener("close", () => { dialog.remove(); if (this.element === dialog) this.element = null; });
    this.doc.body.append(dialog);
    this.element = dialog;
    return dialog;
  }

  rules(roles) {
    const section = this.node("section", "", "thread-instructions-rules");
    section.setAttribute("aria-labelledby", "thread-instructions-rules-title");
    const heading = this.node("h3", "Folder rules");
    heading.id = "thread-instructions-rules-title";
    const provider = ThreadInstructions.provider(roles.client);
    const files = roles.rule_files || [];
    section.append(heading, this.node("p", files.length
      ? provider + " also reads these files from the folder by itself. They stay separate from the thread's instructions."
      : "No rule files for " + provider + " in this folder.", "muted"));
    if (files.length) {
      const list = this.node("ul");
      for (const file of files.slice(0, 20)) list.append(this.node("li", file.path));
      if (files.length > 20) list.append(this.node("li", "and " + (files.length - 20) + " more", "muted"));
      section.append(list);
    }
    return section;
  }

  // Editable dialog for a New Session draft. Resolves after Save, Clear or Cancel.
  async edit(draft, {onSave} = {}) {
    const client = draft.session.client || "codex";
    const roles = await this.roles(client, draft.session.cwd, {refresh: true});
    const current = ThreadInstructions.normalized(draft.binding);
    const dialog = this.dialog();
    const form = this.node("form");
    const title = this.node("h2", "Thread instructions");
    title.id = "thread-instructions-title";
    form.append(title, this.node("p", roles.summary + " They can't be changed after the thread starts.", "muted"));

    let agent = null;
    if (roles.supports_primary_agent) {
      const agentField = this.node("label", "Agent");
      agent = this.node("select");
      agent.append(new Option("None", ""));
      for (const item of roles.primary_agents) {
        const option = new Option(item.name + (item.scope === "personal" ? " (personal)" : ""), item.name);
        if (item.description) option.title = item.description;
        agent.append(option);
      }
      if (current.primary_agent && !roles.primary_agents.some(item => item.name === current.primary_agent))
        agent.append(new Option(current.primary_agent + " (not found)", current.primary_agent));
      agent.value = current.primary_agent || "";
      agentField.append(agent);
      if (!roles.primary_agents.length) agentField.append(this.node("span", "No agents found. " + roles.primary_agent_note, "muted"));
      form.append(agentField);
    } else {
      form.append(this.node("p", roles.primary_agent_note, "muted"));
    }
    const field = this.node("label", "System instructions");
    const text = this.node("textarea");
    text.rows = 10; text.maxLength = 40000;
    text.placeholder = "For example: You review changes for correctness and test coverage. Don't edit files.";
    text.value = current.system_instructions || "";
    text.disabled = !roles.supports_system_instructions && !text.value;
    const count = this.node("span", "", "thread-instructions-count muted");
    count.setAttribute("role", "status");
    const updateCount = () => {
      const bytes = ThreadInstructions.bytes(text.value.trim());
      // The limit is in bytes; show the count only when it is close to mattering.
      count.textContent = bytes.toLocaleString() + " of " + roles.maximum_bytes.toLocaleString() + " bytes";
      count.hidden = bytes < roles.maximum_bytes * 0.8;
      count.classList.toggle("over-limit", bytes > roles.maximum_bytes);
    };
    text.addEventListener("input", updateCount); updateCount();
    field.append(text, count);
    form.append(field);

    form.append(this.rules(roles));

    const error = this.node("p", "", "dialog-error");
    error.setAttribute("role", "alert"); error.hidden = true;
    const actions = this.node("div", "", "dialog-actions");
    const clear = this.node("button", "Clear", "quiet thread-instructions-clear"); clear.type = "button";
    const cancel = this.node("button", "Cancel", "quiet"); cancel.type = "button";
    const save = this.node("button", "Save", "primary"); save.type = "submit";
    actions.append(clear, cancel, save);
    form.append(error, actions);
    dialog.append(form);

    return new Promise(resolve => {
      const finish = value => { dialog.close(); resolve(value); };
      cancel.onclick = () => finish(null);
      clear.onclick = () => { onSave?.({}); finish({}); };
      dialog.addEventListener("cancel", () => resolve(null), {once: true});
      form.onsubmit = event => {
        event.preventDefault();
        const binding = ThreadInstructions.normalized({system_instructions: text.value, primary_agent: agent?.value});
        const problem = ThreadInstructions.problem(binding, roles);
        if (problem) { error.textContent = problem; error.hidden = false; return; }
        onSave?.(binding);
        finish(binding);
      };
      dialog.showModal();
      (text.disabled ? cancel : text).focus();
    });
  }

  // Read-only inspection of a bound thread's pinned selection.
  async inspect(threadId, client) {
    // The single-thread read is the only response that carries the pinned text.
    const detail = await this.api("sessions/" + encodeURIComponent(threadId) + "?limit=1", undefined,
      {headers: {"X-Agent-Coord-History-View": "recent"}});
    const binding = detail?.session?.instruction_binding;
    if (!binding) throw new Error("This thread has no custom instructions.");
    const dialog = this.dialog();
    const form = this.node("form");
    form.method = "dialog";
    const title = this.node("h2", "Thread instructions");
    title.id = "thread-instructions-title";
    form.append(title, this.node("p", "Fixed when this thread was created. To use different instructions, start a new thread.", "muted"));
    if (binding.primary_agent) {
      const agent = this.node("p", "", "thread-instructions-agent");
      agent.append(this.node("span", "Agent: ", "muted"), this.node("strong", binding.primary_agent));
      form.append(agent);
    }
    if (binding.has_system_instructions) {
      const heading = this.node("h3", "System instructions", "thread-instructions-heading");
      heading.id = "thread-instructions-text-title";
      const text = this.node("pre", binding.system_instructions || "", "thread-instructions-text");
      text.tabIndex = 0;
      text.setAttribute("aria-labelledby", heading.id);
      form.append(heading, text);
    }
    const actions = this.node("div", "", "dialog-actions");
    const close = this.node("button", "Close", "quiet"); close.value = "close";
    const again = this.node("button", "New thread with these instructions", "primary"); again.type = "button";
    again.onclick = () => {
      dialog.close();
      this.onNewThread?.({client, binding: ThreadInstructions.normalized(binding)});
    };
    actions.append(close, again);
    form.append(actions);
    dialog.append(form);
    dialog.showModal();
    close.focus();
  }
}
globalThis.ThreadInstructions = ThreadInstructions;
if (typeof module !== "undefined") module.exports = ThreadInstructions;
