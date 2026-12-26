"use strict";
(() => {
  const commands = [
    {name: "/cd", arguments: "[directory]", description: "Show or change the working directory"},
    {name: "/model", arguments: "[model-id] [effort]", description: "List or select a model for the next message"},
    {name: "/effort", arguments: "[level]", description: "Show or change reasoning effort"},
    {name: "/permissions", arguments: "[default|yolo]", description: "Show or change session permissions"},
    {name: "/yolo", arguments: "", description: "Full machine access without approval prompts"},
    {name: "/fork", arguments: "", description: "Copy this conversation to a new thread"},
    {name: "/compact", arguments: "[instructions]", description: "Summarize earlier conversation context"},
    {name: "/close", arguments: "", description: "Stop and close this thread, keeping its history"},
    {name: "/help", arguments: "", description: "Show available commands and usage"},
    {name: "/fast", arguments: "[on|off|status]", description: "Toggle Codex Fast mode for subsequent messages", codexOnly: true},
    {name: "/ultrafast", arguments: "[on|off|status]", description: "Toggle Codex Ultrafast mode for subsequent messages", codexOnly: true},
  ];

  function warningIcon(doc) {
    const icon = doc.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("aria-hidden", "true");
    icon.setAttribute("focusable", "false");
    const path = doc.createElementNS(icon.namespaceURI, "path");
    path.setAttribute("d", "M10.4 4.5a1.85 1.85 0 0 1 3.2 0l8 14A1.7 1.7 0 0 1 20.1 21H3.9a1.7 1.7 0 0 1-1.5-2.5z M12 9v5 M12 17v.1");
    icon.append(path);
    return icon;
  }

  function modelMatch(command, prefix) {
    if (!prefix) return [0, 0];
    const names = [command.name, command.displayName || ""].map(name => name.toLowerCase());
    const tokens = [...new Set(names.flatMap(name => name.split(/[^a-z0-9.]+/)).filter(Boolean))];
    // Family/version prefixes and UI qualifiers should not outrank the name
    // someone types, such as Terra in gpt-6.1-terra.
    const meaningful = tokens.filter(token => /^[a-z]/.test(token) &&
      !["gpt", "model", "default", "recommended", "thinking", "reasoning"].includes(token));
    const rank = names.includes(prefix) ? 0 : meaningful.includes(prefix) ? 1 :
      meaningful.some(token => token.startsWith(prefix)) ? 2 :
      names.some(name => name.startsWith(prefix)) ? 3 :
      tokens.some(token => token.startsWith(prefix)) ? 4 : Infinity;
    return [rank, rank === 1 || rank === 2 ? meaningful.length : 0];
  }

  class ChatSlashCommands {
    constructor({input, menu, getThread, getSession = () => ({}), loadModels = async () => [], loadSkills = async () => [],
      catalogs = new Map(), getModelClients = () => [getSession()?.client || "codex"],
      onSelectModel = () => {}, getCommands = () => commands, onComplete = () => {}, canComplete, onReplace = () => {}, onChange}) {
      Object.assign(this, {input, menu, getThread, getSession, loadModels, loadSkills, getModelClients,
        onSelectModel, getCommands, onComplete, canComplete, onReplace, onChange});
      this.conversation = menu.id === "slash-commands";
      if (this.conversation) {
        const view = input.ownerDocument.defaultView;
        const fit = () => this.fitMenu();
        view?.addEventListener("resize", fit);
        view?.visualViewport?.addEventListener("resize", fit);
        view?.visualViewport?.addEventListener("scroll", fit);
        if (view?.ResizeObserver) {
          const observer = new view.ResizeObserver(fit);
          observer.observe(menu);
          observer.observe(menu.parentElement);
        }
        menu.addEventListener("scroll", () => this.updateScrollIndicator());
      }
      this.catalogs = catalogs;
      this.skillCatalogs = new Map();
      this.skillLoading = new Set();
      this.skillErrors = new Map();
      this.loading = new Set();
      this.modelErrors = new Set();
      this.matches = [];
      this.index = 0;
      input.addEventListener("input", event => {
        this.dismissed = null;
        this.skillErrors.clear();
        this.modelErrors.clear();
        if (event.isComposing) this.close();
        else this.render();
      });
      input.addEventListener("compositionstart", () => { this.composing = true; this.close(); });
      input.addEventListener("compositionend", () => { this.composing = false; this.render(); });
      input.addEventListener("focus", () => { this.dismissed = null; this.skillErrors.clear(); this.modelErrors.clear(); this.render(); });
      input.addEventListener("blur", () => this.close());
      input.addEventListener("click", () => this.render());
      input.addEventListener("keyup", () => this.render());
      input.ownerDocument.addEventListener("selectionchange", () => this.render());
      // Keep the caret in the composer when choosing a suggestion with a pointer.
      menu.addEventListener("mousedown", event => event.preventDefault());
      menu.addEventListener("pointerdown", event => event.preventDefault());
    }

    query() {
      const input = this.input;
      if (this.composing || !this.canComplete() || input.disabled || input.ownerDocument.activeElement !== input ||
          input.selectionStart !== input.selectionEnd) return null;
      const caret = input.selectionStart;
      const skill = /(?:^|[\s(\[{])\$([\w:.-]*)$/.exec(input.value.slice(0, caret));
      if (skill) return {kind: "skill", prefix: "$" + skill[1].toLowerCase(), start: caret - skill[1].length - 1,
        end: caret + /^[\w:.-]*/.exec(input.value.slice(caret))[0].length};
      const command = /^([ \t]*)(\/[^\s]*)/.exec(input.value);
      if (!command || caret <= command[1].length) return null;
      if (caret <= command[0].length) return {kind: "command",
        prefix: input.value.slice(command[1].length, caret).toLowerCase(), start: command[1].length, end: command[0].length};
      const name = command[2].toLowerCase();
      if (!this.getCommands().some(command => command.name === name)) return null;
      if (["/fast", "/ultrafast"].includes(name) && (this.getSession()?.client || "codex") !== "codex") return null;
      if (!["/model", "/effort", "/permissions", "/fast", "/ultrafast"].includes(name) || /[\r\n]/.test(input.value.slice(0, caret))) return null;
      // Track token boundaries so editing an argument keeps its neighbors intact.
      const tokens = [...input.value.matchAll(/"[^"\r\n]*(?:"|$)|'[^'\r\n]*(?:'|$)|[^\s]+/g)];
      let index = tokens.findIndex(token => caret >= token.index && caret <= token.index + token[0].length);
      if (index < 0) index = tokens.filter(token => token.index < caret).length;
      const token = tokens[index], start = token && token.index <= caret ? token.index : caret;
      const end = start === token?.index ? start + token[0].length : caret;
      const unquote = value => value.replace(/^["']|["']$/g, "");
      const kind = ["/fast", "/ultrafast"].includes(name) && index === 1 ? "speed" :
        name === "/permissions" && index === 1 ? "permissions" :
        name === "/model" && index === 1 ? "model" :
        (name === "/effort" && index === 1) || (name === "/model" && index === 2) ? "effort" : null;
      if (!kind) return null;
      return {kind, start, end, prefix: unquote(input.value.slice(start, caret)).toLowerCase(),
        model: name === "/model" && index === 2 ? unquote(tokens[1][0]) : this.getSession()?.model};
    }

    models(client = this.getSession()?.client || "codex") {
      if (!this.catalogs.has(client) && !this.loading.has(client) && !this.modelErrors.has(client)) {
        this.loading.add(client);
        Promise.resolve().then(() => this.loadModels(client)).then(models => {
          this.loading.delete(client);
          this.catalogs.set(client, models);
          // Re-evaluate the current draft and provider, not the one that started the request.
          this.render();
        }, () => {
          // Leave manual commands usable; another input/focus can retry the request.
          this.loading.delete(client);
          this.modelErrors.add(client);
          this.render();
        });
      }
      return this.catalogs.get(client) || [];
    }

    suggestions(query) {
      if (query.kind === "skill") return this.skills().map(skill => ({name: "$" + skill.name,
        arguments: skill.scope || "", description: skill.description || ""}));
      if (query.kind === "command") {
        const session = this.getSession() || {}, client = session.client || "codex";
        return this.getCommands().filter(command => (!command.codexOnly || client === "codex") &&
          (command.name !== "/compact" || session.supports_compaction !== false))
          .map(command => command.name === "/compact" && ["codex", "muse"].includes(client) ?
            {...command, arguments: ""} : command);
      }
      if (query.kind === "speed") return [
        {name: "on", arguments: "", description: "Enable this speed mode"},
        {name: "off", arguments: "", description: "Use standard speed"},
        {name: "status", arguments: "", description: "Show the current speed mode"},
      ];
      if (query.kind === "permissions") return [
        {name: "default", arguments: "", description: "Configured permissions with approval prompts"},
        {name: "yolo", arguments: "", description: "Full machine access without approval prompts"},
      ];
      if (query.kind === "model") {
        const clients = this.getModelClients();
        const labels = {codex: "Codex", claude: "Claude Code", antigravity: "Google Antigravity", kimi: "Kimi Code", muse: "Muse Code"};
        return clients.flatMap(client => this.models(client).map(model => ({name: model.model, displayName: model.displayName, client,
          group: clients.length > 1 ? labels[client] || client : null,
          arguments: [clients.length > 1 ? labels[client] || client : "", model.displayName || ""].filter(Boolean).join(" · "),
          description: model.description || ""})));
      }
      if (!query.model) return [];
      const models = this.models();
      const model = models.find(model => model.model === query.model || model.resolvedModel === query.model);
      return (model?.supportedReasoningEfforts || []).map(effort => ({name: effort.reasoningEffort,
        arguments: "", description: effort.description || ""}));
    }

    skills() {
      const session = {...this.getSession()}, key = this.skillKey(session);
      if (!this.skillCatalogs.has(key) && !this.skillLoading.has(key) && !this.skillErrors.has(key)) {
        this.skillLoading.add(key);
        Promise.resolve().then(() => this.loadSkills(session)).then(skills => {
          this.skillLoading.delete(key);
          this.skillCatalogs.set(key, skills);
          this.render();
        }, () => {
          this.skillLoading.delete(key);
          this.skillErrors.set(key, "Skills unavailable. Type to retry.");
          this.render();
        });
      }
      return this.skillCatalogs.get(key) || [];
    }

    skillKey(session = this.getSession() || {}) {
      return JSON.stringify([session.client || "codex", session.cwd || ""]);
    }

    pending(query) {
      return query?.kind === "skill" ? this.skillLoading.has(this.skillKey()) :
        query?.kind === "model" ? this.getModelClients().some(client => this.loading.has(client)) :
        query?.kind === "effort" && this.loading.has(this.getSession()?.client || "codex");
    }

    updateScrollIndicator() {
      const menu = this.menu;
      if (!this.inline || menu.hidden || !menu.style) return;
      const extent = menu.scrollHeight;
      const size = menu.clientHeight;
      menu.style.setProperty("--completion-thumb", extent > size ? 100 * size / extent + "%" : "0%");
      menu.style.setProperty("--completion-position", extent > size ? 100 * menu.scrollTop / (extent - size) + "%" : "0%");
    }

    fitMenu() {
      const menu = this.menu;
      if (!this.inline || menu.hidden || !menu.style) return;
      // The conversation clips its contents below the workspace bar. A vh
      // limit alone can leave the first option behind that bar.
      const viewport = menu.ownerDocument.defaultView.visualViewport;
      const conversation = menu.closest(".conversation");
      const mobile = menu.ownerDocument.body.classList.contains("mobile-chat");
      let boundary = conversation.getBoundingClientRect().top;
      const offset = viewport?.offsetTop || 0;
      const bottom = menu.getBoundingClientRect().bottom + (this.lift || 0);
      const lift = viewport ? Math.max(0, bottom - (offset + viewport.height)) : 0;
      if (mobile) {
        const header = conversation.querySelector(".conversation-head");
        const headerEnd = header?.getBoundingClientRect().bottom;
        // In a very short viewport, retain room for at least one choice.
        const first = this.options[0];
        if (first && bottom - lift - headerEnd >= first.offsetHeight + 2 * first.offsetTop) {
          boundary = Math.max(boundary, headerEnd);
        }
      }
      this.lift = lift;
      menu.style.setProperty("--completion-lift", lift + "px");
      menu.style.setProperty("--completion-room", Math.floor(bottom - lift - Math.max(boundary, offset)) + "px");
      if (mobile && menu.getAttribute("data-completion") === "command") this.fitCommandRows();
      this.reveal();
      this.updateScrollIndicator();
    }

    // Size the opening view independently of scroll position. Leave a
    // complete command name above the edge when its effect cannot fit.
    fitCommandRows() {
      const menu = this.menu;
      menu.style.removeProperty("--completion-break");
      if (menu.scrollHeight <= menu.clientHeight) return;
      const edge = menu.clientHeight;
      const row = this.options.find(option => option.offsetTop + option.offsetHeight > edge);
      if (!row || row === this.options[0]) return;
      const effect = row.querySelector("small"), name = row.querySelector("strong");
      const cut = effect.offsetTop >= name.offsetTop + name.offsetHeight - 1 && effect.offsetTop <= edge ?
        effect.offsetTop : row.offsetTop;
      menu.style.setProperty("--completion-break", cut + 2 * menu.clientTop + "px");
    }

    // Scroll only the list. Return whether the choice was visible before
    // scrolling, so an unseen choice takes a second deliberate key press.
    reveal() {
      const row = this.options[this.index], menu = this.menu;
      if (!row) return false;
      if (!menu.clientHeight) return false;
      const top = menu.getBoundingClientRect().top + menu.clientTop;
      const rect = row.getBoundingClientRect();
      const start = rect.top - top, end = rect.bottom - top - menu.clientHeight;
      if (rect.height > menu.clientHeight) {
        if (start <= 1 && end >= -1) return true;
        menu.scrollTop += start;
      } else if (start < -1) menu.scrollTop += Math.floor(start);
      else if (end > 1) menu.scrollTop += Math.ceil(end);
      else return true;
      return false;
    }

    close() {
      this.menu.hidden = true;
      if (this.input.getAttribute("aria-controls") === this.menu.id) {
        this.input.setAttribute("aria-expanded", "false");
        this.input.removeAttribute("aria-activedescendant");
      }
    }

    draftKey() {
      return JSON.stringify([this.getThread(), this.input.value, this.input.selectionStart]);
    }

    render(force = false) {
      const query = this.query();
      const key = this.draftKey();
      if (!query || this.dismissed === key) { this.close(); return; }
      this.inline = this.conversation && query.kind !== "skill";
      if (this.conversation) {
        if (this.inline) this.menu.setAttribute("data-completion", query.kind);
        else this.menu.removeAttribute("data-completion");
      }
      const suggestions = this.suggestions(query);
      const matches = query.kind === "model" ? suggestions.map(command => ({command, rank: modelMatch(command, query.prefix)}))
        .filter(item => Number.isFinite(item.rank[0]))
        .sort((a, b) => a.rank[0] - b.rank[0] || a.rank[1] - b.rank[1]).map(item => item.command) :
        suggestions.filter(command => query.kind === "skill" ? command.name.slice(1).toLowerCase().includes(query.prefix.slice(1)) :
          command.name.toLowerCase().startsWith(query.prefix));
      if (!matches.length) {
        this.matches = []; this.options = [];
        const status = this.pending(query) ? (query.kind === "skill" ? "Loading skills…" : "Loading models…") :
          query.kind === "skill" ? this.skillErrors.get(this.skillKey()) : null;
        if (!status) { this.close(); return; }
        const message = this.input.ownerDocument.createElement("div");
        message.className = "slash-command"; message.setAttribute("role", "status"); message.textContent = status;
        this.menu.replaceChildren(message); this.menu.hidden = false;
        this.input.setAttribute("aria-controls", this.menu.id);
        this.input.setAttribute("aria-expanded", "true");
        this.input.removeAttribute("aria-activedescendant");
        this.signature = null;
        this.fitMenu();
        return;
      }
      const session = this.inline && query.kind === "model" ? this.getSession() : null;
      const signature = JSON.stringify([matches, session?.client, session?.model]);
      if (!force && !this.menu.hidden && key === this.key && signature === this.signature) return;
      if (key !== this.key || signature !== this.signature) {
        const previous = session && key === this.key && this.matches[this.index];
        this.index = previous ? Math.max(0, matches.findIndex(item =>
          item.client === previous.client && item.name === previous.name)) : 0;
      }
      this.signature = signature;
      this.key = key;
      this.matches = matches;
      this.menu.hidden = false;
      this.input.setAttribute("aria-controls", this.menu.id);
      this.menu.setAttribute("aria-label", query.kind === "model" ? "Models" : query.kind === "effort" ? "Reasoning effort" :
        query.kind === "permissions" ? "Permissions" : query.kind === "speed" ? "Codex speed" : query.kind === "skill" ? "Skills" : "Slash commands");
      this.input.setAttribute("aria-expanded", "true");
      this.menu.replaceChildren();
      const doc = this.input.ownerDocument;
      this.options = [];
      let group = null, groupName = null;
      for (const [index, command] of matches.entries()) {
        if (command.group && command.group !== groupName) {
          groupName = command.group;
          group = doc.createElement("div");
          group.setAttribute("role", "group");
          group.setAttribute("aria-label", groupName);
          this.menu.append(group);
        }
        const option = doc.createElement("div");
        option.id = this.menu.id + "-" + index;
        option.className = "slash-command";
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", String(index === this.index));
        const name = doc.createElement("strong"); name.textContent = command.name;
        const usage = doc.createElement("span"); usage.textContent = command.arguments;
        const description = doc.createElement("small"); description.textContent = command.description;
        if (this.inline && (query.kind === "permissions" && command.name === "yolo" ||
            query.kind === "command" && ["/yolo", "/close"].includes(command.name))) {
          option.setAttribute("data-warning", "");
          name.append(warningIcon(doc));
        }
        if (session) {
          if (session.client && session.client === command.client && session.model && session.model === command.name) {
            option.setAttribute("aria-current", "true");
          }
          usage.textContent = [command.group, command.displayName !== command.name && command.displayName].filter(Boolean).join(" · ");
        }
        option.append(name, usage, description);
        option.addEventListener("click", () => {
          if (this.inline) {
            this.render();
            if (option !== this.options[index]) return;
          }
          this.choose(index, true);
        });
        (command.group ? group : this.menu).append(option);
        this.options.push(option);
      }
      this.input.setAttribute("aria-activedescendant", this.menu.id + "-" + this.index);
      this.fitMenu();
    }

    choose(index, apply = false) {
      const query = this.query(), command = this.matches[index];
      if (!query || !command || this.menu.hidden) return;
      const suffix = this.input.value.slice(query.end);
      // Replace only the active token; retain arguments already entered.
      const completion = command.name + (suffix ? "" : " ");
      this.onReplace(query.start, query.end, completion);
      this.input.setRangeText(completion, query.start, query.end, "end");
      const next = this.query();
      this.dismissed = next && next.kind !== query.kind ? null :
        this.draftKey();
      this.close();
      if (query.kind === "model") this.onSelectModel({client: command.client, model: command.name});
      this.onChange();
      const complete = query.kind !== "skill" && (query.kind !== "command" || !command.arguments);
      this.onComplete({query, command, apply: apply && complete});
      this.render();
    }

    keydown(event) {
      if (event.isComposing || event.keyCode === 229 || this.composing || event.shiftKey || event.ctrlKey || event.altKey || event.metaKey) return false;
      const accept = event.key === "Enter" || event.key === "Tab";
      if (accept && event.repeat && this.completionKey === event.key) {
        event.preventDefault();
        return true;
      }
      if (accept && !event.repeat) this.completionKey = null;
      this.render();
      if (event.key === "Escape" && this.query()) {
        this.dismissed = this.draftKey();
        this.close();
        event.preventDefault();
        return true;
      }
      if (this.menu.hidden) return false;
      if (!["ArrowDown", "ArrowUp", "Enter", "Tab"].includes(event.key)) return false;
      event.preventDefault();
      if (accept && this.inline) {
        this.completionKey = event.key;
        if (event.repeat || !this.reveal()) return true;
      }
      // A cold catalog must not let Enter submit the unfinished token as a prompt.
      if (!this.matches.length) return true;
      if (accept) this.choose(this.index, event.key === "Enter");
      else {
        const previous = this.index;
        this.index = (this.index + (event.key === "ArrowDown" ? 1 : -1) + this.matches.length) % this.matches.length;
        if (this.inline) {
          this.options[previous].setAttribute("aria-selected", "false");
          const active = this.options[this.index];
          active.setAttribute("aria-selected", "true");
          this.input.setAttribute("aria-activedescendant", active.id);
          this.reveal();
        } else {
          this.render(true);
          this.options[this.index].scrollIntoView({block: "nearest"});
        }
      }
      return true;
    }
  }
  globalThis.ChatSlashCommands = ChatSlashCommands;
})();
