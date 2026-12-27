/* Desktop-only command palette; injected before bridge.js. */
(() => {
  "use strict";
  const normalize = value => String(value || "").normalize("NFKD").replace(/\p{M}/gu, "").toLocaleLowerCase();
  const styles = `
    #desktop-command-dialog {
      --palette-offset: min(8vh, var(--space-16)); /* drift-ok: shared by dialog placement and available height */
      --palette-secondary: color-mix(in srgb, var(--muted) 75%, var(--ink));
      width: min(var(--dialog-lg), calc(100vw - var(--space-6)));
      max-height: calc(100dvh - var(--palette-offset) - var(--space-4));
      margin: var(--palette-offset) auto auto; padding: 0; overflow: hidden;
      background: var(--surface); color: var(--ink); font: var(--text-base)/var(--leading-snug) var(--font-sans);
    }
    #desktop-command-dialog:has(#desktop-command-input:placeholder-shown) {
      max-height: calc(100dvh - var(--palette-offset) - var(--space-6));
    }
    #desktop-command-dialog[open] { display: flex; flex-direction: column; }
    #desktop-command-dialog .palette-heading, #desktop-command-dialog .palette-footer {
      display: flex; flex: none; align-items: center; gap: var(--space-3); padding: var(--space-3) var(--space-4);
    }
    #desktop-command-dialog .palette-heading { border-bottom: 1px solid var(--line); }
    #desktop-command-dialog .palette-heading:focus-within { border-color: var(--accent); }
    #desktop-command-dialog .palette-close { min-width: var(--space-10); min-height: var(--space-8);
      padding: var(--space-1) var(--space-2); font-size: var(--text-md); }
    #desktop-command-input { flex: 1; min-width: 0; padding: var(--space-1) 0; border: 0; outline: none;
      background: transparent; color: var(--ink); font-size: var(--text-xl); box-shadow: none; caret-color: var(--accent); }
    #desktop-command-input::placeholder { color: var(--palette-secondary); opacity: 1; }
    #desktop-command-results {
      list-style: none; margin: 0; padding: var(--space-2); /* drift-ok: clear browser list margins */ overscroll-behavior: contain;
      overflow-y: auto; min-height: 0; max-height: calc(var(--dialog-sm) + var(--space-2)); }
    #desktop-command-results:has([data-kind=Search]:not(:only-child)) { padding-bottom: 0; }
    #desktop-command-results [role=option] { display: flex; align-items: center; gap: var(--space-3);
      padding: var(--space-1) var(--space-3); min-height: var(--space-10); border-radius: var(--radius-md);
      cursor: pointer; background: var(--surface); }
    #desktop-command-dialog svg { flex: none; color: var(--palette-secondary); }
    #desktop-command-results [data-kind=Search] { position: sticky; bottom: 0; border-top: 1px solid transparent;
      color: var(--accent); padding-block: var(--space-2); }
    #desktop-command-results [data-kind=Search]:not(:only-child) { border-top-color: var(--line-strong); border-radius: 0; }
    #desktop-command-results [data-kind=Search] svg { color: inherit; }
    #desktop-command-results [role=option][aria-selected=true] {
      --palette-secondary: var(--on-accent); background: var(--accent); color: var(--on-accent);
    }
    #desktop-command-results .palette-copy { flex: 1; min-width: 0; }
    #desktop-command-results .palette-title { display: flex; gap: var(--space-2); align-items: baseline; }
    #desktop-command-results .palette-title strong { flex: none; width: min(45%, var(--qualifier-width));
      font-weight: 600; font-variant-numeric: tabular-nums; }
    #desktop-command-results .palette-label, #desktop-command-results strong, #desktop-command-results .palette-detail {
      display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }
    #desktop-command-results .palette-detail { font-size: var(--text-sm); color: var(--palette-secondary); }
    #desktop-command-results [data-kind=Search] .palette-detail { white-space: normal; }
    #desktop-command-dialog kbd { flex: none; font: 500 var(--text-md)/var(--leading-snug) var(--font-sans);
      color: inherit; letter-spacing: 0.06em; border-color: color-mix(in srgb, currentColor 24%, transparent); }
    #desktop-command-dialog .palette-footer { container-type: inline-size; flex-wrap: wrap; justify-content: space-between;
      padding-block: var(--space-2); border-top: 1px solid var(--line); background: var(--paper); }
    @container (max-width: 33em) {
      #desktop-command-status .palette-refine { display: none; }
    }
    #desktop-command-dialog p { margin: 0; font-size: var(--text-sm); color: var(--palette-secondary); }
    #desktop-command-dialog .palette-help:not([hidden]) { display: flex; align-items: center; gap: var(--space-2); }
    #desktop-command-dialog .palette-help kbd { color: var(--ink); }
    #desktop-command-dialog:has(button:focus) .palette-help { visibility: hidden; }
    #desktop-command-status .palette-error { color: var(--danger); }
    #desktop-command-dialog .palette-retry kbd { display: inline-block; pointer-events: none; min-width: 3em; margin-left: var(--space-2); font-size: var(--text-sm); }
    #desktop-command-dialog .palette-retry kbd::before { content: "Tab"; }
    #desktop-command-dialog .palette-retry:focus kbd::before { content: "↵"; }
    #desktop-command-dialog:has(.palette-close:focus) .palette-retry kbd { visibility: hidden; }
    #desktop-command-dialog .palette-feedback { display: flex; align-items: center; gap: var(--space-2); }
    #desktop-command-dialog .palette-retry { flex: none; min-height: var(--space-8); padding: var(--space-1) var(--space-3);
      color: var(--accent); font-size: var(--text-md); }
    #desktop-command-dialog .palette-retry[hidden] { display: none; }
    #desktop-command-dialog .palette-retry:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    @media (max-width: 560px) {
      #desktop-command-input { font-size: var(--text-lg); }
      #desktop-command-dialog .palette-heading, #desktop-command-dialog .palette-footer { gap: var(--space-2); padding-inline: var(--space-3); }
      #desktop-command-results [role=option] { gap: var(--space-2); padding-inline: var(--space-2); }
    }
    @media (max-height: 360px) {
      #desktop-command-dialog { --palette-offset: var(--space-2); }
      #desktop-command-dialog .palette-help:not([hidden]) { display: none; }
      #desktop-command-results [data-kind=Search] { position: static; }
    }
    @media (forced-colors: active) {
      #desktop-command-results [aria-selected=true], #desktop-command-input:focus,
      #desktop-command-dialog .palette-retry:focus-visible { outline: 2px solid Highlight; outline-offset: -2px; }
    }
  `;

  function icon(document, kind) {
    const paths = {
      Action: "M5 5l5 5-5 5M11 15h5",
      Thread: "M5 3h10a3 3 0 0 1 3 3v6a3 3 0 0 1-3 3H9l-5 3v-3a3 3 0 0 1-2-3V6a3 3 0 0 1 3-3Z",
      Search: "M14 8.5a5.5 5.5 0 1 1-11 0 5.5 5.5 0 1 1 11 0ZM13 13l4 4",
    };
    const namespace = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(namespace, "svg"), path = document.createElementNS(namespace, "path");
    for (const [name, value] of Object.entries({width: 18, height: 18, viewBox: "0 0 20 20", "aria-hidden": true,
      fill: "none", stroke: "currentColor", "stroke-width": 1.6, "stroke-linecap": "round", "stroke-linejoin": "round"})) {
      svg.setAttribute(name, value);
    }
    path.setAttribute("d", paths[kind]); svg.append(path);
    return svg;
  }

  // Compare only displayed names. Keep the original path intact for matching and accessibility.
  function qualifier(entry, results) {
    const peers = results.filter(other => other !== entry && other.kind === "Thread" && other.label === entry.label);
    if (!peers.length) return "";
    const directories = item => String(item.cwd || "").split("/").filter(Boolean);
    const parts = directories(entry), alternatives = peers.map(directories);
    for (let length = 1; length <= parts.length; length++) {
      const suffix = parts.slice(-length).join("/");
      if (alternatives.every(path => path.slice(-length).join("/") !== suffix)) return suffix;
    }
    if (entry.project && peers.every(other => other.project !== entry.project)) return entry.project;
    return entry.id.slice("thread:".length);
  }

  class DesktopCommandPalette {
    constructor({document, actions, loadThreads, selectThread, searchConversations, onError}) {
      Object.assign(this, {document, actions, loadThreads, selectThread, searchConversations, onError});
      this.entries = []; this.results = []; this.active = 0; this.generation = 0;
      const element = (tag, id, text) => {
        const node = document.createElement(tag);
        if (id) node.id = id;
        if (text) node.textContent = text;
        return node;
      };
      const style = element("style", "desktop-command-style", styles);
      document.head.append(style);
      this.dialog = element("dialog", "desktop-command-dialog");
      this.dialog.setAttribute("aria-label", "Commands and threads");
      const heading = element("div"); heading.className = "palette-heading";
      const close = element("button", null, "Esc");
      close.type = "button"; close.className = "palette-close";
      close.setAttribute("aria-label", "Close command palette");
      close.onclick = () => this.close();
      this.input = element("input", "desktop-command-input");
      this.input.type = "text"; this.input.placeholder = "Search commands, threads or messages…";
      if (!searchConversations) this.input.placeholder = "Search commands or threads…";
      this.input.autocomplete = "off"; this.input.spellcheck = false;
      for (const [name, value] of Object.entries({role: "combobox", "aria-label": "Search commands and threads",
        "aria-autocomplete": "list", "aria-controls": "desktop-command-results", "aria-expanded": "false"})) {
        this.input.setAttribute(name, value);
      }
      this.list = element("ul", "desktop-command-results");
      this.list.setAttribute("role", "listbox"); this.list.setAttribute("aria-label", "Commands and threads");
      this.status = element("p", "desktop-command-status"); this.status.setAttribute("role", "status");
      this.refine = element("span", null, " · Type to narrow");
      this.refine.className = "palette-refine";
      this.loadError = element("span", null, "Threads could not load.");
      this.loadError.className = "palette-error";
      this.assurance = element("span", null, " Commands still work.");
      heading.append(icon(document, "Search"), this.input, close);
      const footer = element("div"); footer.className = "palette-footer";
      const help = element("p"); help.className = "palette-help";
      this.help = help;
      this.operation = element("span");
      this.arrows = element("kbd", null, "↑ ↓");
      this.navigate = element("span", null, "Navigate");
      help.append(this.arrows, this.navigate, element("kbd", null, "↵"), this.operation);
      const feedback = element("div"); feedback.className = "palette-feedback";
      this.retry = element("button", null, "Retry");
      const hint = element("kbd");
      hint.setAttribute("aria-hidden", "true");
      this.retry.append(hint);
      this.retry.type = "button"; this.retry.className = "palette-retry";
      this.retry.addEventListener("click", () => {
        if (this.dialog.open && this.failure && !this.loading) this.requestThreads(false);
      });
      // WebKit can skip buttons on Tab and leave the window. Only during
      // failure, put Retry next to the query and keep Close in the sequence.
      const recoveryOrder = [this.input, this.retry, close];
      for (const [index, control] of recoveryOrder.entries()) {
        control.addEventListener("keydown", event => {
          if (!this.failure || event.key !== "Tab" || event.defaultPrevented || event.isComposing ||
              event.keyCode === 229 || event.altKey || event.ctrlKey || event.metaKey ||
              this.document.activeElement !== control) return;
          event.preventDefault();
          const next = (index + (event.shiftKey ? -1 : 1) + recoveryOrder.length) % recoveryOrder.length;
          recoveryOrder[next].focus({preventScroll: true});
        });
      }
      feedback.append(this.status, this.retry);
      footer.append(feedback, help);
      this.dialog.append(heading, this.list, footer);
      const Observer = document.defaultView?.ResizeObserver;
      if (Observer) new Observer(() => {
        if (this.dialog.open) this.revealActive();
      }).observe(this.list);
      document.body.append(this.dialog);
      this.input.addEventListener("input", () => this.render(true));
      this.input.addEventListener("keydown", event => {
        if (event.isComposing || event.keyCode === 229 || this.document.activeElement !== this.input) return;
        if (["ArrowDown", "ArrowUp"].includes(event.key)) {
          event.preventDefault();
          if (this.results.length) this.setActive((this.active + (event.key === "ArrowDown" ? 1 : -1) + this.results.length) % this.results.length);
        } else if (event.key === "Enter") {
          event.preventDefault();
          if (!event.repeat && this.document.hasFocus() && this.revealActive()) this.activate(this.active);
        } else if (event.key === "Escape") {
          event.preventDefault(); this.close();
        }
      });
      this.dialog.addEventListener("cancel", event => { event.preventDefault(); this.close(); });
      this.dialog.addEventListener("click", event => {
        if (event.target !== this.dialog) return;
        const rect = this.dialog.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) this.close();
      });
    }

    toggle() {
      if (this.dialog.open) { this.close(); return true; }
      if (this.document.querySelector("dialog[open]")) return false;
      this.returnFocus = this.document.activeElement;
      this.entries = this.actions().map(entry => ({...entry, kind: "Action"}));
      this.input.value = "";
      this.dialog.showModal();
      this.input.setAttribute("aria-expanded", "true");
      this.requestThreads(true);
      return true;
    }

    requestThreads(resetSelection) {
      this.loading = true; this.failure = false;
      const controller = this.controller = new AbortController();
      const generation = ++this.generation;
      this.render(resetSelection);
      this.input.focus({preventScroll: true});
      Promise.resolve().then(() => this.loadThreads(controller.signal)).then(threads => {
        if (!this.dialog.open || generation !== this.generation) return;
        const seen = new Set();
        for (const thread of threads) {
          if (typeof thread.thread_id !== "string" || !thread.thread_id || seen.has(thread.thread_id)) continue;
          seen.add(thread.thread_id);
          this.entries.push({id: "thread:" + thread.thread_id, kind: "Thread", label: thread.title || "Untitled thread",
            cwd: thread.cwd, project: thread.project_name,
            detail: [thread.project_name, thread.repository_name, thread.cwd].filter(Boolean).join(" · "),
            run: () => this.selectThread(thread.thread_id)});
        }
        this.loading = false; this.render();
      }).catch(() => {
        if (!this.dialog.open || generation !== this.generation) return;
        this.loading = false; this.failure = true; this.render();
      });
    }

    close(restoreFocus = true) {
      if (!this.dialog.open) return;
      ++this.generation; this.controller?.abort();
      this.dialog.close(); this.input.setAttribute("aria-expanded", "false");
      if (restoreFocus && this.returnFocus?.isConnected && !this.returnFocus.disabled) this.returnFocus.focus({preventScroll: true});
      this.returnFocus = null;
    }

    render(reset = false) {
      const selected = reset ? null : this.results[this.active]?.id;
      const query = normalize(this.input.value).trim(), words = query.split(/\s+/).filter(Boolean);
      const matches = this.entries.filter(entry => words.every(word =>
        normalize(entry.label + " " + (entry.detail || "") + " " + (entry.keywords || "")).includes(word)));
      if (query) matches.sort((a, b) => Number(!normalize(a.label).startsWith(query)) - Number(!normalize(b.label).startsWith(query)));
      this.results = matches.slice(0, 60);
      if (query && this.searchConversations) {
        const text = this.input.value.trim();
        this.results.push({id: "search-conversations", kind: "Search", label: "Search messages for “" + text + "”",
          detail: "All projects, including closed conversations", run: () => this.searchConversations(text)});
      }
      this.list.replaceChildren();
      let qualifierLength = 0;
      for (const [index, entry] of this.results.entries()) {
        const row = this.document.createElement("li"); row.id = "desktop-command-option-" + index;
        row.setAttribute("role", "option"); row.setAttribute("aria-selected", "false");
        row.dataset.entry = entry.id; row.dataset.kind = entry.kind;
        row.title = [entry.label, entry.detail].filter(Boolean).join(" · ");
        row.setAttribute("aria-label", [entry.kind, row.title, entry.shortcut].filter(Boolean).join(" · "));
        row.append(icon(this.document, entry.kind));
        const copy = this.document.createElement("span"); copy.className = "palette-copy";
        const label = this.document.createElement("span"); label.className = "palette-label"; label.textContent = entry.label;
        const title = this.document.createElement("span"); title.className = "palette-title";
        const prefix = entry.kind === "Thread" && qualifier(entry, this.results);
        if (prefix) {
          const folder = this.document.createElement("strong"); folder.textContent = prefix;
          qualifierLength = Math.max(qualifierLength, prefix.length);
          title.append(folder);
          row.setAttribute("aria-label", prefix + " · " + row.getAttribute("aria-label"));
        }
        title.append(label); copy.append(title);
        if (entry.detail) {
          const detail = this.document.createElement("span"); detail.className = "palette-detail";
          detail.textContent = prefix && prefix === entry.project ? entry.detail.slice(prefix.length).replace(/^ · /, "") : entry.detail;
          if (detail.textContent) copy.append(detail);
        }
        row.append(copy);
        if (entry.shortcut) { const key = this.document.createElement("kbd"); key.textContent = entry.shortcut; row.append(key); }
        row.addEventListener("mousemove", event => {
          if ((event.movementX || event.movementY) && this.active !== index) this.setActive(index, false);
        });
        row.addEventListener("mousedown", event => event.preventDefault());
        row.addEventListener("click", () => { if (this.results[index] === entry && row.isConnected) this.activate(index); });
        this.list.append(row);
      }
      // Size the shared column once from the displayed strings, without measuring each row.
      if (qualifierLength) this.list.style.setProperty("--qualifier-width", Math.min(20, qualifierLength + 1) + "ch");
      const count = matches.length > 60 ? "First 60 matches" :
        matches.length ? matches.length + " match" + (matches.length === 1 ? "" : "es") :
          query && this.searchConversations ? "No commands or threads" : "No matching commands or threads.";
      if (this.failure) {
        if (this.status.firstChild !== this.loadError) this.status.replaceChildren(this.loadError, this.assurance);
      } else {
        this.status.textContent = this.loading ? "Loading threads…" : count;
        if (!this.loading && matches.length > 60) this.status.append(this.refine);
      }
      this.retry.hidden = this.retry.disabled = !this.failure;
      this.arrows.hidden = this.navigate.hidden = this.results.length < 2;
      this.help.hidden = !this.results.length;
      this.setActive(Math.max(0, this.results.findIndex(entry => entry.id === selected)));
    }

    // A scroll can hide the selection behind the pinned message search. Reveal it
    // on the first press and require a new Enter before running the command.
    revealActive() {
      const row = this.list.children[this.active];
      if (!row) return false;
      const bounds = this.list.getBoundingClientRect(), rect = row.getBoundingClientRect();
      const last = this.list.children[this.results.length - 1];
      let bottom = bounds.bottom;
      if (last !== row && last.dataset.kind === "Search") bottom = Math.min(bottom, last.getBoundingClientRect().top);
      if (rect.top < bounds.top - 1) this.list.scrollTop += Math.floor(rect.top - bounds.top);
      else if (rect.bottom > bottom + 1) this.list.scrollTop += Math.ceil(rect.bottom - bottom);
      else return true;
      return false;
    }

    setActive(index, scroll = true) {
      this.active = index;
      const rows = Array.from(this.list.children);
      for (const [i, row] of rows.entries()) row.setAttribute("aria-selected", String(i === index));
      if (rows[index]) {
        this.input.setAttribute("aria-activedescendant", rows[index].id);
        this.operation.textContent = {Action: "Run command", Thread: "Open thread", Search: "Search messages"}[this.results[index].kind];
        if (scroll) this.revealActive();
      } else this.input.removeAttribute("aria-activedescendant");
    }

    activate(index) {
      if (!this.dialog.open || !this.results[index]) return;
      const entry = this.results[index];
      this.close(false);
      Promise.resolve().then(() => entry.run()).then(result => {
        if (result === false) throw new Error("This command is no longer available.");
      }).catch(this.onError);
    }
  }
  globalThis.DesktopCommandPalette = DesktopCommandPalette;
  if (typeof module !== "undefined") module.exports = DesktopCommandPalette;
})();
