"use strict";
/* Asks in the workspace: the sidebar entry and count, the view where the user resolves them, and the
   strip that shows a conversation's own asks. Everything loads from this one established URL, so an
   older backend can serve it before its update. */
(() => {
  // Display copy. The view's name and wording are defaults the owner may change: change them here only.
  const copy = {
    viewName: "Queue",
    summary: "What agents need from you.",
    sections: {open: "Open", snoozed: "Snoozed", resolved: "Resolved"},
    kinds: {decision: "Decision", action: "Action", approval: "Approval", review: "Review", request: "Request"},
    // The control that records each resolution, and how a recorded resolution reads.
    resolve: {answered: "Answer", done: "Mark done", not_done: "Not done", approved: "Approve", declined: "Decline",
      accepted: "Accept", changes_requested: "Request changes", granted: "Grant", dismissed: "Dismiss"},
    resolved: {answered: "Answered", done: "Done", not_done: "Not done", approved: "Approved", declined: "Declined",
      accepted: "Accepted", changes_requested: "Changes requested", granted: "Granted", dismissed: "Dismissed"},
    groups: {blocking: "Blocking", overdue: "Overdue", unassigned: "No project"},
    empty: {
      open: "Nothing needs you. Agents file an ask here when they need a decision, an action, an approval, a review or a resource.",
      snoozed: "No snoozed asks.",
      resolved: "No resolved asks yet. Each ask you resolve is recorded here.",
      filtered: "No resolved asks match these filters.",
    },
    legacyNotice: "Showing decisions only. Kinds, notes, snooze, dismissal and the resolved log appear once the backend update is applied.",
    // A conversation's own asks: the open ones above its composer, its resolutions in the side panel.
    thread: {
      label: "Asks from this conversation",
      waiting: count => count + (count === 1 ? " ask" : " asks") + " waiting for you",
      snoozed: count => count + (count === 1 ? " snoozed ask" : " snoozed asks"),
      blocking: count => count + " blocking",
      history: "Resolved asks",
      earlier(count) { return count + " earlier in the " + copy.viewName + "'s " + copy.sections.resolved + " section."; },
    },
    // Typing an answer and pressing Enter resolves the ask; Shift+Enter or Discuss in thread comments without closing it.
    reply: {
      placeholder: "Type an answer…",
      label: "Answer",
      send: "Answer",
      sendTitle: "Resolve this ask with your answer.",
      hint: "Enter resolves · Shift+Enter discusses in thread",
      converse: "Discuss in thread",
      converseTitle: "Send a comment to the thread without closing this ask, or open the thread.",
      converseHere: "Discuss in thread",
      converseHereTitle: "Send a comment to this thread without closing this ask, or quote in the composer below.",
      mark: age => "You replied " + (age === "just now" ? age : age + " ago"),
      external: "This thread runs outside Ribbon Field, so a reply cannot reach it from here. Choose a resolution to send your text as its note.",
      /* How a reply names its ask to the agent: number, title and that it is still open. */
      reference(ask) {
        const title = splitQuestion(ask.question).title;
        const short = title.length > REPLY_TITLE_CHARACTERS ? title.slice(0, REPLY_TITLE_CHARACTERS - 1).trimEnd() + "…" : title;
        return "Re ask #" + ask.id + " \"" + short + "\" (still open): ";
      },
    },
    entryTitle(count, blocking) {
      if (!count) return this.viewName;
      return count + (count === 1 ? " ask" : " asks") + " waiting for you" + (blocking ? " · " + blocking + " blocking" : "");
    },
  };
  const SECTIONS = ["open", "snoozed", "resolved"];
  const SNOOZE_CHOICES = [["hour", "In 1 hour"], ["three_hours", "In 3 hours"], ["tomorrow", "Tomorrow at 9 AM"], ["week", "Next week"]];
  const REFRESH_MILLISECONDS = 5000;
  // The resolved log changes rarely, so a conversation rereads it at most this often.
  const RESOLVED_REREAD_MILLISECONDS = 60000;
  const LONG_TEXT_CHARACTERS = 240, LONG_TEXT_LINES = 3;
  // A reply quotes this much of its ask's title.
  const REPLY_TITLE_CHARACTERS = 120;
  // Where this browser keeps the user's last reply to each open ask, for a backend that does not record it.
  const REPLIES_STORAGE_KEY = "agent-coord.ask-replies";
  // A conversation's side panel lists this many of its resolutions; the rest are in the view.
  const THREAD_HISTORY_ROWS = 10;
  // Fields whose focus means the user is typing; asks.css grows the phone strip for the same fields.
  const EDITING_FIELD = "input:not([type=checkbox]):not([type=radio]):not([type=range]), textarea";

  function formatAge(seconds) {
    if (!Number.isFinite(seconds) || seconds < 60) return "just now";
    if (seconds < 3600) return Math.floor(seconds / 60) + "m";
    if (seconds < 86400) return Math.floor(seconds / 3600) + "h";
    return Math.floor(seconds / 86400) + "d";
  }
  function formatEffort(minutes) {
    if (!Number.isFinite(minutes) || minutes <= 0) return "";
    if (minutes < 60) return minutes + " min";
    const hours = Math.floor(minutes / 60), rest = minutes % 60;
    return hours + " h" + (rest ? " " + rest + " min" : "");
  }
  function formatDay(iso, now) {
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return "";
    const options = {month: "short", day: "numeric"};
    if (date.getFullYear() !== new Date(now).getFullYear()) options.year = "numeric";
    return date.toLocaleDateString(undefined, options);
  }
  function formatMoment(iso, now) {
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return "";
    return formatDay(iso, now) + ", " + date.toLocaleTimeString(undefined, {hour: "numeric", minute: "2-digit"});
  }
  /* Unix seconds for a snooze choice, in the user's local time. */
  function snoozeUntil(choice, now) {
    const date = new Date(now);
    if (choice === "hour") date.setHours(date.getHours() + 1);
    else if (choice === "three_hours") date.setHours(date.getHours() + 3);
    else if (choice === "tomorrow") { date.setDate(date.getDate() + 1); date.setHours(9, 0, 0, 0); }
    else if (choice === "week") { date.setDate(date.getDate() + 7); date.setHours(9, 0, 0, 0); }
    else return null;
    return Math.floor(date.getTime() / 1000);
  }
  /* The first line of an ask is its title; anything after it is detail. */
  function splitQuestion(question) {
    const text = String(question ?? "").trim();
    const end = text.indexOf("\n");
    return end < 0 ? {title: text, detail: ""} : {title: text.slice(0, end).trim(), detail: text.slice(end + 1).trim()};
  }
  /* Long supporting text starts collapsed so one ask cannot fill the view. */
  function isLong(text) {
    return text.length > LONG_TEXT_CHARACTERS || text.split("\n").length > LONG_TEXT_LINES;
  }
  /* Blocking first, then overdue, then by project; each group oldest first. */
  function openGroups(items) {
    const oldestFirst = (a, b) => b.age_seconds - a.age_seconds || a.id - b.id;
    const blocking = items.filter(ask => ask.blocking).sort(oldestFirst);
    const overdue = items.filter(ask => !ask.blocking && ask.overdue).sort(oldestFirst);
    const projects = new Map();
    for (const ask of items.filter(ask => !ask.blocking && !ask.overdue)) {
      const label = ask.project_label || ask.project_name || "";
      if (!projects.has(label)) projects.set(label, []);
      projects.get(label).push(ask);
    }
    const groups = [];
    if (blocking.length) groups.push({key: "blocking", title: copy.groups.blocking, urgent: true, items: blocking});
    if (overdue.length) groups.push({key: "overdue", title: copy.groups.overdue, urgent: false, items: overdue});
    const labels = [...projects.keys()].sort((a, b) => !a - !b || a.localeCompare(b));
    for (const label of labels) {
      groups.push({key: "project:" + label, title: label || copy.groups.unassigned, urgent: false,
        items: projects.get(label).sort(oldestFirst)});
    }
    return groups;
  }
  /* Where an ask's link leads: a web page, a place in the app, an HTML result, or a file path to copy. */
  function linkTarget(ask) {
    const link = ask.link;
    if (!link) return null;
    if (link.startsWith("https://")) {
      let url;
      try { url = new URL(link); } catch { return null; }
      // A Status page is named by what it is; the path identifies it on any host.
      const label = /^\/status\/(reports|operations)\//.test(url.pathname) ? "Open Status report"
        : /^\/status\/deliveries\//.test(url.pathname) ? "Open Status delivery" : "Open " + url.host;
      return {type: "url", href: link, label};
    }
    if (link.startsWith("agentcoord://")) return {type: "app", href: link, label: "Open in Ribbon Field"};
    if (link.startsWith("/")) {
      const name = link.split("/").filter(Boolean).pop() || link;
      if (/\.html?$/i.test(link)) {
        return {type: "preview", label: "Open " + name,
          href: "/html-preview?" + new URLSearchParams({thread: ask.session_id, path: link})};
      }
      return {type: "path", path: link, label: "Copy path"};
    }
    return null;
  }

  /* Rows for one ask, open or resolved, and the controls that resolve it. The view and a
     conversation's strip build the same rows. A subclass supplies resolve, snooze and legacy. */
  /* Add text to a message draft without losing what is there, and leave the cursor after it. */
  function addToDraft(input, text, view = globalThis) {
    const draft = input.value;
    if (!draft.includes(text.trim())) {
      const separator = !draft || draft.endsWith("\n\n") ? "" : draft.endsWith("\n") ? "\n" : "\n\n";
      input.value = draft + separator + text;
      if (view.Event) input.dispatchEvent?.(new view.Event("input", {bubbles: true}));
    }
    input.focus?.({preventScroll: true});
    input.setSelectionRange?.(input.value.length, input.value.length);
  }

  // The form contract is identical in Ribbon Field and Status; each host owns submission and drafts.
  function structuredAskForm(document, fields, values = {}, {disabled = false, prefix = "ask"} = {}) {
    const node = (tag, text, className) => {
      const item = document.createElement(tag);
      if (text != null) item.textContent = text;
      if (className) item.className = className;
      return item;
    };
    const element = node("div", null, "ask-fields"), controls = [], checks = [];
    for (const [index, field] of fields.entries()) {
      const key = field.id, kind = field.type === "bool" ? "boolean" : field.type;
      if (!Object.hasOwn(values, key)) Object.defineProperty(values, key, {value: field.default ?? null, writable: true, enumerable: true, configurable: true});
      const section = node("div", null, "ask-field"), label = node("label", (field.label || field.name || key) + (field.required ? " *" : ""));
      const id = `${prefix}-field-${index}`, error = node("p", null, "ask-field-error");
      error.id = id + "-error"; error.hidden = true; error.setAttribute("role", "alert");
      section.dataset.fieldId = key;
      const line = node("div", null, "ask-field-control");
      section.append(label, line);
      const interactive = [], refreshers = [];
      const change = value => {
        values[key] = value;
        error.hidden = true;
        for (const refresh of refreshers) refresh();
      };
      const register = input => {
        input.disabled = disabled;
        controls.push(input); interactive.push(input);
        input.setAttribute("aria-describedby", (field.help_text ? id + "-help " : "") + id + "-error");
        return input;
      };
      const button = (text, handler) => {
        const control = register(node("button", text)); control.type = "button"; control.onclick = handler; return control;
      };
      const numeric = kind === "number" || kind === "rating";
      const min = field.min ?? undefined, max = field.max ?? undefined;
      const ranged = kind === "rating" && Number.isFinite(min) && Number.isFinite(max) && max >= min;
      const compact = ranged && Number.isInteger(min) && Number.isInteger(max) && max >= min && max - min <= 12 && (field.step == null || field.step === 1);
      if (compact || kind === "boolean") {
        const group = node("div", null, "ask-field-choices"); group.id = id;
        group.setAttribute("role", "group"); group.setAttribute("aria-label", label.textContent);
        const options = kind === "boolean" ? [[true, "Yes"], [false, "No"]]
          : Array.from({length: max - min + 1}, (_, offset) => [min + offset, String(min + offset)]);
        section.style?.setProperty("--ask-choice-count", String(options.length));
        for (const [value, text] of options) {
          const choice = button(text, () => change(values[key] === value && !field.required ? null : value));
          choice.setAttribute("aria-label", (field.label || field.name || key) + ": " + text);
          refreshers.push(() => choice.setAttribute("aria-pressed", String(values[key] === value)));
          group.append(choice);
        }
        line.append(group);
      } else {
        let input;
        if (kind === "select") {
          input = register(node("select"));
          const blank = node("option", "Choose…"); blank.value = ""; input.append(blank);
          (field.options || []).forEach((raw, position) => {
            const option = typeof raw === "string" ? {value: raw, label: raw} : raw;
            const item = node("option", option.label); item.value = String(position); input.append(item);
          });
          const optionValues = (field.options || []).map(option => typeof option === "string" ? option : option.value);
          input.value = values[key] == null ? "" : String(optionValues.findIndex(value => value === values[key]));
          input.onchange = () => change(input.value === "" ? null : optionValues[Number(input.value)]);
        } else {
          input = register(node(kind === "textarea" ? "textarea" : "input"));
          if (kind !== "textarea") input.type = numeric ? "number" : kind;
          if (numeric) {
            if (min != null) input.min = String(min);
            if (max != null) input.max = String(max);
            input.step = String(field.step ?? "any"); input.placeholder = "Not set"; input.inputMode = "decimal";
          }
          input.value = values[key] == null ? "" : String(values[key]);
          input.oninput = () => change(input.value === "" ? null : numeric ? Number(input.value) : input.value);
        }
        input.id = id; label.htmlFor = id; input.required = Boolean(field.required);
        input.setAttribute("aria-label", field.label || field.name || key);
        if (ranged) {
          const slider = register(node("input")); slider.type = "range"; slider.min = String(min); slider.max = String(max);
          slider.step = String(field.step ?? 1); slider.setAttribute("aria-label", label.textContent + " slider");
          slider.oninput = () => change(Number(slider.value));
          refreshers.push(() => {
            slider.value = String(values[key] ?? min);
            slider.setAttribute("aria-valuetext", values[key] == null ? "Not set" : String(values[key]) + (field.unit || ""));
            input.value = values[key] == null ? "" : String(values[key]);
          });
          line.append(slider);
        }
        line.append(input);
      }
      if (field.unit) line.append(node("span", field.unit, "ask-field-unit"));
      if (ranged && !compact && !field.required) line.append(button("Clear", () => change(null)));
      if (field.help_text) { const help = node("p", field.help_text, "ask-field-help"); help.id = id + "-help"; section.append(help); }
      section.append(error); element.append(section);
      for (const refresh of refreshers) refresh();
      checks.push(() => {
        const value = values[key];
        let message = field.required && (value == null || typeof value === "string" && !value.trim()) ? "Please fill in this field." : "";
        if (!message && numeric && value != null && (!Number.isFinite(value) || (min != null && value < min) || (max != null && value > max))) {
          message = "Enter a number" + (min != null ? " from " + min : "") + (max != null ? " to " + max : "") + ".";
        }
        error.textContent = message; error.hidden = !message;
        for (const input of interactive) input.setAttribute("aria-invalid", String(Boolean(message)));
        return message ? interactive[0] : null;
      });
    }
    return {element, controls, values, validate() {
      const failed = checks.map(check => check()).filter(Boolean);
      failed[0]?.focus(); return !failed.length;
    }};
  }
  function structuredAskValues(document, fields, values) {
    const list = document.createElement("dl"); list.className = "ask-values";
    for (const field of fields || []) {
      const value = values?.[field.id]; if (value == null) continue;
      const label = document.createElement("dt"), text = document.createElement("dd");
      label.textContent = field.label || field.name || field.id;
      const option = (field.options || []).find(option => typeof option === "string" ? option === value : option.value === value);
      text.textContent = typeof value === "boolean" ? value ? "Yes" : "No" : String(option?.label ?? value) + (field.unit === "%" ? "%" : field.unit ? " " + field.unit : "");
      list.append(label, text);
    }
    return list;
  }

  class AskRows {
    isSnoozed(ask) {
      // Initial workspace hydration can contain the saved deadline without the
      // overview endpoint's derived flag. Recheck it as snoozes expire, too.
      if (ask.snoozed_until) return new Date(ask.snoozed_until).getTime() > this.clock();
      return Boolean(ask.snoozed);
    }

    node(tag, text, className) {
      const element = this.document.createElement(tag);
      if (text != null && text !== "") element.textContent = text;
      if (className) element.className = className;
      return element;
    }
    button(text, callback, className) {
      const button = this.node("button", text, className); button.type = "button";
      button.onclick = () => Promise.resolve().then(callback).catch(error => this.fail(error));
      return button;
    }
    /* Supporting text that collapses when long, with a control to read all of it. */
    passage(text, className) {
      const paragraph = this.node("p", text, className);
      if (!isLong(text)) return [paragraph];
      paragraph.className = className + " ask-clamped";
      const toggle = this.button("Show more", () => {
        const collapsed = paragraph.className.includes("ask-clamped");
        paragraph.className = collapsed ? className : className + " ask-clamped";
        toggle.textContent = collapsed ? "Show less" : "Show more";
        toggle.setAttribute("aria-expanded", String(collapsed));
      }, "ask-more");
      toggle.setAttribute("aria-expanded", "false");
      return [paragraph, toggle];
    }
    heading(ask) {
      const {title, detail} = splitQuestion(ask.question);
      return {title: this.node("h4", title, "ask-title"), detail: detail ? this.passage(detail, "ask-detail") : []};
    }
    threadControl(ask) {
      const thread = this.button(ask.thread_title, () => this.openThread(ask.session_id), "ask-thread");
      thread.title = "Open this thread";
      return thread;
    }
    linkControl(ask) {
      const target = linkTarget(ask);
      if (!target) return null;
      if (target.type === "path") {
        const control = this.button(target.label, async () => {
          await this.copyText(target.path);
          control.textContent = "Copied";
        }, "quiet ask-link");
        control.title = target.path;
        return control;
      }
      const link = this.node("a", target.label, "ask-link");
      link.href = target.href;
      link.title = ask.link;
      if (target.type === "app" && this.navigate) {
        link.onclick = event => { event?.preventDefault?.(); this.navigate(target.href); };
      } else {
        link.target = "_blank";
        link.rel = "noopener noreferrer";
      }
      return link;
    }
    /* An open ask. `snoozed` gives the row the control that shows it again; `grouped` means a
       heading above already says it is blocking; `thread` names the asking thread, and without it
       the row is in that thread's own conversation; `fold` makes the title a control that opens
       and closes the rest of the row. */
    buildRow(ask, {snoozed: snoozedSection = false, grouped = false, thread = true, fold = null} = {}) {
      const element = this.node("article", "", "ask-row");
      element.dataset.id = String(ask.id);
      element.dataset.kind = ask.kind || "decision";
      const head = this.node("div", "", "ask-head");
      const heading = this.heading(ask);
      head.append(heading.title);
      let disclosure = null, caret = null;
      if (fold) {
        const text = heading.title.textContent;
        heading.title.textContent = "";
        disclosure = this.button(text, () => fold(ask), "ask-title-toggle");
        heading.title.append(disclosure);
        caret = this.node("span", "", "thread-asks-caret"); caret.setAttribute("aria-hidden", "true");
        head.append(caret);
      }
      const meta = this.node("p", "", "ask-meta");
      const age = this.node("span", "", "ask-age");
      const blocking = this.node("span", copy.groups.blocking, "ask-flag ask-flag-urgent");
      const stale = this.node("span", "", "ask-flag ask-flag-attention");
      const due = this.node("span", "", "ask-flag");
      const snoozed = this.node("span", "", "ask-flag");
      // In a conversation the meta line reads in priority order: Blocking leads, separated by dots.
      if (!thread) meta.append(blocking);
      meta.append(this.node("span", copy.kinds[ask.kind || "decision"] || ask.kind, "ask-kind"));
      const effort = formatEffort(ask.effort_minutes);
      if (effort) meta.append(this.node("span", (thread ? "takes about " : "about ") + effort, "ask-effort"));
      meta.append(age, ...(thread ? [this.threadControl(ask), blocking] : []), stale, due, snoozed);
      // The link is where the user starts, so it sits with the title's meta, not at the far edge.
      const link = this.linkControl(ask);
      if (link) meta.append(link);
      element.append(head, meta);
      const background = thread ? element : this.node("div", "", "ask-background");
      background.append(...heading.detail);
      if (ask.unblocks) {
        const unblocks = this.node("p", "", "ask-unblocks");
        unblocks.append(this.node("span", "Unblocks", "ask-label"), this.node("span", ask.unblocks));
        (thread ? background : element).append(unblocks);
      }
      if (ask.context) background.append(...this.passage(ask.context, "ask-context"));
      let details = null;
      if (!thread && background.children.length) {
        // The rationale stays in view, clamped to two lines; More opens the rest in place.
        background.id = "ask-background-" + ask.id;
        details = this.button("More", () => {
          const open = !background.classList.contains("ask-background-open");
          background.classList.toggle("ask-background-open", open);
          details.textContent = open ? "Less" : "More";
          details.setAttribute("aria-label", open ? "Show less context" : "Show more context");
          details.setAttribute("aria-expanded", String(open));
        }, "ask-context-toggle ask-text-control");
        details.setAttribute("aria-label", "Show more context");
        details.setAttribute("aria-expanded", "false");
        details.setAttribute("aria-controls", background.id);
        element.append(background, details);
      }

      const legacy = this.legacy;
      const kind = ask.kind || "decision";
      const resolutions = ask.resolutions || ["answered", "dismissed"];
      const decision = kind === "decision";
      const form = this.node("form", "", "ask-resolve" + (ask.fields?.length ? " ask-resolve-structured" : ""));
      // The asks view can open over the conversation that shows the same ask; distinct prefixes keep field IDs unique.
      const structured = ask.fields?.length
        ? structuredAskForm(this.document, ask.fields, {}, {prefix: (thread ? "ask-" : "thread-ask-") + ask.id}) : null;
      if (structured) { form.noValidate = true; form.append(structured.element); }
      // A structured decision without preset options has no other resolution: Answer commits its
      // fields, so it is the row's primary action even while the optional note is empty.
      const commitsFields = Boolean(structured) && decision && !(ask.options || []).length;
      // Every ask takes a reply in the user's own words. The same text is the note when a resolution is chosen.
      const input = this.node("input", "", "ask-note"); input.type = "text"; input.maxLength = 4000;
      input.placeholder = copy.reply.placeholder;
      input.setAttribute("aria-label", copy.reply.label + ": " + ask.question);
      const send = this.node("button", copy.reply.send, "ask-send" + (commitsFields ? " primary" : "")); send.type = "submit";
      send.title = copy.reply.sendTitle;
      const reply = this.node("div", "", "ask-reply");
      // In a conversation a structured ask's note sits under More. Answer sits beside More when it is the only
      // resolution; otherwise it stays in the hidden reply row as the form's default button for Enter in the note.
      if (thread || !structured) reply.append(input, send);
      else if (!commitsFields) reply.append(send);
      const hint = this.node("p", copy.reply.hint, "ask-hint"); hint.hidden = true;
      // What the user last replied, while the ask stays open.
      const replied = this.node("p", "", "ask-unblocks ask-replied");
      const repliedWhen = this.node("span", "", "ask-label"), repliedText = this.node("span", "");
      replied.append(repliedWhen, repliedText);
      const error = this.node("p", "", "ask-row-error"); error.setAttribute("role", "alert"); error.hidden = true;
      const controls = [input, send, ...(structured?.controls || [])];
      const record = {element, controls, error, input};
      // A folded row keeps its title and meta line; what was typed in it stays.
      record.fold = folded => {
        if (!disclosure) return;
        element.className = "ask-row" + (folded ? " ask-row-folded" : "");
        disclosure.setAttribute("aria-expanded", String(!folded));
        caret.textContent = folded ? "▸" : "▾";
        caret.dataset.open = String(!folded);
        if (!folded && details) this.document.defaultView?.requestAnimationFrame?.(() => record.measureContext());
      };
      // More appears only when the rationale runs past its two lines.
      record.measureContext = () => {
        if (!details || background.classList.contains("ask-background-open") || !background.isConnected) return;
        details.hidden = background.scrollHeight <= background.clientHeight + 1;
      };
      const text = () => input.value.trim();
      const note = () => text() ? {note: text()} : {};
      // Once there is text, show concise shortcut guidance for resolving vs discussing.
      record.sync = () => { hint.hidden = !text(); };
      input.oninput = record.sync;
      const fieldValues = () => structured ? {values: {...structured.values}} : {};
      const resolveWith = resolution => () => {
        if (resolution !== "dismissed" && structured && !structured.validate()) return;
        return this.resolve(ask, {resolution, ...note(), ...(resolution === "dismissed" ? {} : fieldValues())}, record);
      };
      const submitAnswer = () => {
        if (structured) {
          if (!structured.validate()) return;
          const resolution = decision ? "answered" : resolutions.find(r => r !== "dismissed");
          return this.resolve(ask, {resolution, ...fieldValues(), ...(text() ? decision ? {answer: text()} : note() : {})}, record);
        }
        if (!text()) { input.focus?.(); return; }
        if (legacy) return this.resolve(ask, {answer: text()}, record);
        if (decision || resolutions.includes("answered")) {
          return this.resolve(ask, {resolution: "answered", answer: text()}, record);
        }
        const primaryResolution = resolutions.find(r => r !== "dismissed") || resolutions[0] || "answered";
        return this.resolve(ask, primaryResolution === "answered"
          ? {resolution: "answered", answer: text()}
          : {resolution: primaryResolution, note: text()}, record);
      };
      // Enter and the primary Answer button resolve the ask directly.
      form.onsubmit = event => {
        event?.preventDefault?.();
        return submitAnswer();
      };
      // Shift+Enter sends a non-resolving comment to the asking thread.
      input.onkeydown = event => {
        if (event?.isComposing || event?.keyCode === 229) return;
        if (event?.key === "Enter" && event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey) {
          event.preventDefault?.();
          if (!text()) { input.focus?.(); return; }
          return Promise.resolve().then(() => this.reply(ask, text(), record)).catch(err => this.fail(err));
        }
      };
      // One row of controls: the kind's resolutions at a fixed left edge, quiet text controls after them.
      const entry = this.node("div", "", "ask-entry");
      const later = this.node("div", "", "ask-later");
      const choices = !thread && decision ? this.node("div", "", "ask-choices") : entry;
      if (decision) {
        // A decision closes on one of its options, or via Enter / Answer with typed text.
        for (const option of ask.options || []) {
          const choice = this.button(option, () => this.resolve(ask,
            legacy ? {option} : {resolution: "answered", option, ...note(), ...fieldValues()}, record), "ask-option");
          controls.push(choice); choices.append(choice);
        }
      } else {
        const [affirm, ...others] = resolutions.filter(resolution => resolution !== "dismissed");
        if (affirm) {
          const primary = this.button(copy.resolve[affirm] || affirm, resolveWith(affirm), "ask-affirm");
          controls.push(primary); entry.append(primary);
        }
        for (const resolution of others) {
          const other = this.button(copy.resolve[resolution] || resolution, resolveWith(resolution), "quiet");
          controls.push(other); entry.append(other);
        }
      }
      if (structured) { input.placeholder = "Optional note…"; input.setAttribute("aria-label", "Optional note"); }
      if (!thread && decision && choices.children.length) form.append(choices);
      form.append(reply, hint);
      const discuss = () => text() ? this.reply(ask, text(), record) : this.converse(ask, "", record);
      const converse = this.button(thread ? copy.reply.converse : "Discuss",
        discuss, "ask-text-control");
      converse.setAttribute("aria-label", thread ? copy.reply.converse : copy.reply.converseHere);
      converse.title = thread ? copy.reply.converseTitle : copy.reply.converseHereTitle;
      controls.push(converse); later.append(converse);
      if (legacy) {
        // Snooze and dismissal need the updated backend.
      } else if (snoozedSection) {
        const show = this.button("Show now", () => this.snooze(ask, null, record), "ask-text-control");
        controls.push(show); later.append(show);
      } else if (!thread) {
        const choices = this.node("div", "", "ask-snooze-choices"); choices.hidden = true;
        choices.setAttribute("role", "group"); choices.setAttribute("aria-label", "Snooze until");
        choices.id = "ask-snooze-choices-" + ask.id;
        const snooze = this.button("Snooze…", () => {
          const open = choices.hidden;
          for (const child of later.children) child.hidden = open && child !== snooze && child !== choices;
          choices.hidden = !open;
          snooze.setAttribute("aria-expanded", String(open));
          record.positionOptions?.();
        }, "ask-text-control ask-snooze-toggle");
        snooze.setAttribute("aria-label", "Snooze: " + ask.question);
        snooze.setAttribute("aria-expanded", "false");
        snooze.setAttribute("aria-controls", choices.id);
        for (const [value, label] of SNOOZE_CHOICES) {
          const choice = this.button(label, () => this.snooze(ask, snoozeUntil(value, this.clock()), record), "ask-text-control");
          controls.push(choice); choices.append(choice);
        }
        controls.push(snooze); later.append(snooze, choices);
      } else {
        const select = this.node("select", "", "ask-snooze");
        select.setAttribute("aria-label", "Snooze: " + ask.question);
        const placeholder = this.node("option", "Snooze…"); placeholder.value = "";
        select.append(placeholder, ...SNOOZE_CHOICES.map(([value, label]) => {
          const option = this.node("option", label); option.value = value; return option;
        }));
        select.onchange = () => {
          const until = snoozeUntil(select.value, this.clock());
          select.value = "";
          if (until != null) return this.snooze(ask, until, record);
        };
        controls.push(select); later.append(select);
      }
      if (!legacy) {
        const dismiss = this.button(copy.resolve.dismissed, resolveWith("dismissed"), "ask-text-control");
        dismiss.title = "Close this ask without acting on it. The agent is told.";
        controls.push(dismiss); later.append(dismiss);
      }
      if (!thread) {
        // Keep resolutions beside the answer; defer ancillary actions in the same row.
        later.id = "ask-options-" + ask.id;
        later.setAttribute("popover", "auto");
        later.setAttribute("role", "dialog");
        later.setAttribute("aria-label", "Ask options");
        const more = this.button("⋯", () => {}, "ask-options-toggle");
        more.setAttribute("aria-label", "More options for this ask");
        more.setAttribute("aria-expanded", "false");
        more.setAttribute("popovertarget", later.id);
        controls.push(more);
        if (structured) {
          // Structured fields already provide the visible answer; the extra note stays optional.
          later.append(input);
          reply.hidden = true;
          // Without preset options nothing else resolves the ask, so Answer stays in view beside More.
          if (commitsFields) entry.append(send);
          entry.append(more);
        } else reply.append(more);
        record.positionOptions = () => {
          if (!later.matches?.(":popover-open")) return;
          const view = this.document.defaultView, rect = more.getBoundingClientRect();
          const gap = parseFloat(view.getComputedStyle(this.document.documentElement).getPropertyValue("--space-2"));
          later.style.left = Math.max(gap, Math.min(rect.right - later.offsetWidth, view.innerWidth - later.offsetWidth - gap)) + "px";
          later.style.top = Math.max(gap, rect.top - later.offsetHeight - gap) + "px";
        };
        later.addEventListener("toggle", event => {
          const open = event.newState === "open";
          more.setAttribute("aria-expanded", String(open));
          if (open) record.positionOptions();
          else {
            const choices = later.querySelector(".ask-snooze-choices");
            if (choices) {
              for (const child of later.children) child.hidden = child === choices;
              later.querySelector(".ask-snooze-toggle").setAttribute("aria-expanded", "false");
            }
          }
        });
        later.addEventListener("click", event => {
          if (event.target.closest("button") && !event.target.closest(".ask-snooze-toggle") && !event.target.disabled) later.hidePopover();
        }, {capture: true});
      }
      entry.append(later);
      form.append(entry);
      element.append(replied, form, error);

      record.update = current => {
        const now = this.clock();
        age.textContent = "asked " + (formatAge(current.age_seconds) === "just now" ? "just now" : formatAge(current.age_seconds) + " ago");
        blocking.hidden = grouped || !current.blocking;
        stale.hidden = !current.stale;
        stale.textContent = !current.stale ? "" : current.stale_reason === "thread_closed"
          ? "Stale · thread closed" : "Stale · thread idle " + formatAge(current.idle_seconds);
        due.hidden = !current.due_at;
        age.hidden = !Number.isFinite(current.age_seconds);
        due.textContent = current.due_at ? (current.overdue ? "Overdue · due " : "Due ") + formatDay(current.due_at, now) : "";
        due.className = "ask-flag" + (current.overdue ? " ask-flag-attention" : "");
        snoozed.hidden = !this.isSnoozed(current);
        snoozed.textContent = this.isSnoozed(current) ? "Snoozed until " + formatMoment(current.snoozed_until, now) : "";
        const mark = this.replyOf(current);
        replied.hidden = !mark;
        repliedWhen.textContent = mark ? copy.reply.mark(formatAge((now - new Date(mark.at).getTime()) / 1000)) : "";
        repliedText.textContent = mark ? mark.text : "";
        if (mark) replied.title = formatMoment(mark.at, now);
      };
      return record;
    }
    buildResolvedRow(ask, {thread = true} = {}) {
      const element = this.node("article", "", "ask-row ask-row-resolved");
      element.dataset.id = String(ask.id);
      element.dataset.kind = ask.kind;
      const head = this.node("div", "", "ask-head");
      const heading = this.heading(ask);
      head.append(heading.title,
        this.node("span", copy.resolved[ask.resolution] || ask.resolution, "ask-resolution"));
      const meta = this.node("p", "", "ask-meta");
      meta.append(this.node("span", copy.kinds[ask.kind] || ask.kind, "ask-kind"),
        this.node("span", "resolved " + formatMoment(ask.resolved_at, this.clock()), "ask-age"));
      if (thread) meta.append(this.threadControl(ask));
      if (thread && ask.project_label) meta.append(this.node("span", ask.project_label, "ask-project"));
      element.append(head, meta);
      const background = thread ? element : this.node("div", "", "ask-background");
      background.append(...heading.detail);
      if (ask.values != null) element.append(structuredAskValues(this.document, ask.fields, ask.values));
      for (const [label, text] of [["Answer", ask.values != null ? null : ask.answer], ["Note", ask.note]]) {
        if (!text) continue;
        const outcome = this.node("p", "", "ask-unblocks");
        outcome.append(this.node("span", label, "ask-label"), this.node("span", text));
        element.append(outcome);
      }
      return element;
    }
    /* Run one change to an ask from its row: one at a time, and a failure keeps the row and what was typed. */
    async attempt(ask, record, work, {keepsInput = true} = {}) {
      if (this.pending.has(ask.id)) return null;
      this.pending.add(ask.id);
      for (const control of record.controls) control.disabled = true;
      record.error.hidden = true;
      try {
        return await work();
      } catch (error) {
        for (const control of record.controls) control.disabled = false;
        record.error.textContent = (error?.message || String(error)).replace(/[.\s]*$/, ".") + (keepsInput ? " Your input is kept." : "");
        record.error.hidden = false;
        return null;
      } finally { this.pending.delete(ask.id); }
    }
    submit(ask, record, path, body) { return this.attempt(ask, record, () => this.api(path, body)); }
  }

  class AsksView extends AskRows {
    constructor({document, api, openThread, navigate, close, copyText, reopenEnabled = false, clock = () => Date.now(),
                 compose, threadInfo, messageSent, storage, requestId = () => globalThis.crypto.randomUUID()}) {
      super();
      Object.assign(this, {document, api, openThread, navigate, close, copyText, clock,
        compose, threadInfo, messageSent, storage, requestId, reopenEnabled});
      // A backend that records replies says so in its configuration; until then this browser keeps the mark.
      this.replyRecords = false;
      this.replies = this.loadReplies();
      // The dialog is closed until the user opens it; data still loads for the count.
      this.visible = false;
      // An older backend serves this view until its update is applied; it knows only decisions.
      this.legacy = false;
      const $ = id => document.getElementById(id);
      this.elements = {title: $("asks-title"), summary: $("asks-summary"), close: $("close-asks"),
        sections: $("asks-sections"), filters: $("asks-filters"), project: $("asks-filter-project"),
        kind: $("asks-filter-kind"), since: $("asks-filter-since"), notice: $("asks-notice"),
        error: $("asks-error"), status: $("asks-status"), list: $("asks-list")};
      this.section = "open";
      this.open = [];
      this.resolved = [];
      this.loaded = false;
      this.resolvedLoaded = false;
      this.failure = null;
      this.sequence = 0;
      this.records = new Map();
      this.pending = new Set();
      this.signature = null;
      this.tabs = new Map();
      this.setup();
    }
    setup() {
      const {elements} = this;
      elements.title.textContent = copy.viewName;
      elements.summary.textContent = copy.summary;
      elements.sections.setAttribute("aria-label", copy.viewName + " sections");
      for (const section of SECTIONS) {
        const tab = this.button("", () => this.select(section), "asks-section");
        tab.setAttribute("role", "tab");
        tab.setAttribute("aria-controls", "asks-list");
        const count = this.node("span", "", "asks-section-count");
        tab.append(this.node("span", copy.sections[section]), count);
        this.tabs.set(section, {tab, count});
        elements.sections.append(tab);
      }
      elements.close.onclick = () => this.close();
      elements.notice.textContent = copy.legacyNotice;
      for (const [kind, label] of Object.entries(copy.kinds)) {
        const option = this.node("option", label); option.value = kind;
        elements.kind.append(option);
      }
      for (const control of [elements.project, elements.kind, elements.since]) control.onchange = () => this.render();
      elements.filters.onsubmit = event => event?.preventDefault?.();
      this.render();
    }
    fail(error) {
      this.failure = error?.message || String(error);
      this.render();
    }
    async select(section) {
      this.section = section;
      this.render();
      if (section === "resolved") await this.refresh();
    }
    /* Show or hide the view; a hidden view keeps its data current without building rows. */
    setVisible(visible) {
      this.visible = visible;
      if (visible) this.render();
    }
    setLegacy(legacy) {
      if (this.legacy === legacy) return;
      this.legacy = legacy;
      if (legacy) this.section = "open";
      this.records.clear();
      this.signature = null;
      this.render();
    }
    hydrate(asks, {threadId = null, resolved = null} = {}) {
      let items = Array.isArray(asks) ? asks : Array.isArray(asks?.open) ? asks.open : Array.isArray(asks?.data) ? asks.data : null;
      let resolvedItems = Array.isArray(resolved) ? resolved : Array.isArray(asks?.resolved) ? asks.resolved : null;
      // A conversation's hydration replaces only that conversation's asks. Backends before 2026-12-01
      // sent every open ask with each open, and merging those repeated other threads' asks in the count.
      if (threadId) {
        const own = item => item.session_id === threadId;
        items = items?.filter(own) ?? null;
        resolvedItems = resolvedItems?.filter(own) ?? null;
      }
      if (items) {
        ++this.sequence;
        if (threadId) {
          this.open = [...this.open.filter(item => item.session_id !== threadId), ...items];
        } else {
          this.open = items.slice();
          this.loaded = true;
          this.forgetReplies();
        }
        this.failure = null;
      }
      if (resolvedItems) {
        if (threadId && this.resolvedLoaded) {
          this.resolved = [...resolvedItems, ...this.resolved.filter(item => item.session_id !== threadId)];
        } else {
          this.resolved = resolvedItems.slice();
          this.resolvedLoaded = true;
        }
        this.resolvedDue = false;
        this.resolvedReadAt = this.clock();
      }
      this.render();
    }
    async refresh({background = false} = {}) {
      const sequence = ++this.sequence;
      try {
        const options = {priority: background ? "low" : "auto"};
        const requests = [this.api("asks", undefined, options)];
        const log = !this.legacy && (this.resolvedDue || this.visible && this.section === "resolved");
        if (log) requests.push(this.api("asks?status=resolved", undefined, options));
        const [open, resolved] = await Promise.all(requests);
        if (sequence !== this.sequence) return;
        this.open = open.data || [];
        this.forgetReplies();
        if (resolved) {
          this.resolved = resolved.data || [];
          this.resolvedLoaded = true; this.resolvedDue = false; this.resolvedReadAt = this.clock();
        }
        this.loaded = true;
        this.failure = null;
      } catch (error) {
        if (sequence !== this.sequence) return;
        this.failure = error?.message || String(error);
      }
      this.render();
    }
    /* Read the resolved log with the open list. A conversation asks for it; the view reads it only in its own section. */
    readResolved() {
      if (this.legacy) return Promise.resolve();
      this.resolvedDue = true;
      return this.refresh();
    }
    counts() {
      const snoozed = this.open.filter(ask => this.isSnoozed(ask)).length;
      return {open: this.open.length - snoozed, snoozed, blocking: this.open.filter(ask => ask.blocking && !this.isSnoozed(ask)).length};
    }
    filteredResolved() {
      const {project, kind, since} = this.elements;
      let cutoff = null;
      if (since.value) {
        const [year, month, day] = since.value.split("-").map(Number);
        cutoff = new Date(year, month - 1, day).getTime();
      }
      return this.resolved.filter(ask =>
        (!project.value || (ask.project_label || "") === project.value)
        && (!kind.value || ask.kind === kind.value)
        && (cutoff == null || new Date(ask.resolved_at).getTime() >= cutoff));
    }
    render() {
      // An open record from another device can supersede an older cached resolution.
      const openRevisions = new Map(this.open.map(ask => [ask.id, ask.updated_at]));
      this.resolved = this.resolved.filter(ask => !(openRevisions.get(ask.id) > ask.updated_at));
      if (!this.visible) return;
      const {elements} = this, counts = this.counts();
      elements.sections.hidden = this.legacy;
      elements.notice.hidden = !this.legacy;
      for (const [section, {tab, count}] of this.tabs) {
        const selected = section === this.section;
        tab.setAttribute("aria-selected", String(selected));
        tab.className = "asks-section" + (selected ? " asks-section-selected" : "");
        const value = section === "resolved" ? "" : String(counts[section] || "");
        count.textContent = value;
        count.hidden = !value;
      }
      elements.error.textContent = this.failure ? this.failure + " Showing the last loaded asks." : "";
      elements.error.hidden = !this.failure;
      elements.filters.hidden = this.section !== "resolved";
      const ready = this.section === "resolved" ? this.resolvedLoaded : this.loaded;
      elements.status.hidden = ready;
      elements.status.textContent = ready ? "" : this.failure ? "" : "Loading…";
      elements.list.setAttribute("aria-label", copy.sections[this.section]);
      if (!ready) { this.signature = null; elements.list.replaceChildren(); return; }
      if (this.section === "resolved") return this.renderResolved();
      this.renderOpen();
    }
    renderOpen() {
      const snoozedSection = this.section === "snoozed";
      const visible = this.open.filter(ask => this.isSnoozed(ask) === snoozedSection);
      const groups = snoozedSection
        ? (visible.length ? [{key: "snoozed", title: "", urgent: false,
            items: visible.slice().sort((a, b) => String(a.snoozed_until).localeCompare(String(b.snoozed_until)))}] : [])
        : openGroups(visible);
      const live = new Set();
      for (const group of groups) for (const ask of group.items) {
        const key = this.section + ":" + ask.id;
        live.add(key);
        if (!this.records.has(key)) this.records.set(key, this.buildRow(ask, {snoozed: snoozedSection, grouped: !snoozedSection}));
        this.records.get(key).update(ask);
      }
      for (const key of [...this.records.keys()]) if (!live.has(key)) this.records.delete(key);
      // Reuse rows across refreshes so a typed note, focus and selection survive.
      const signature = this.section + "|" + groups.map(group => group.key + ":" + group.items.map(ask => ask.id).join(",")).join("|");
      if (signature === this.signature) return;
      this.signature = signature;
      const {list} = this.elements;
      const active = this.document.activeElement;
      const selectionStart = active?.selectionStart, selectionEnd = active?.selectionEnd;
      list.replaceChildren();
      if (!groups.length) {
        list.append(this.node("p", copy.empty[this.section], "asks-empty"));
        return;
      }
      for (const group of groups) {
        const section = this.node("section", "", "ask-group" + (group.urgent ? " ask-group-urgent" : ""));
        if (group.title) {
          const heading = this.node("h3", group.title, "ask-group-title");
          heading.append(this.node("span", String(group.items.length), "ask-group-count"));
          section.append(heading);
        }
        for (const ask of group.items) section.append(this.records.get(this.section + ":" + ask.id).element);
        list.append(section);
      }
      if (active && list.contains?.(active)) {
        active.focus?.();
        if (selectionStart != null) active.setSelectionRange?.(selectionStart, selectionEnd);
      }
    }
    renderResolved() {
      const {elements} = this;
      this.signature = null;
      const labels = [...new Set(this.resolved.map(ask => ask.project_label || "").filter(Boolean))].sort((a, b) => a.localeCompare(b));
      const selected = elements.project.value;
      const first = elements.project.children[0];
      elements.project.replaceChildren(first, ...labels.map(label => {
        const option = this.node("option", label); option.value = label; return option;
      }));
      elements.project.value = labels.includes(selected) ? selected : "";
      const items = this.filteredResolved();
      elements.list.replaceChildren();
      if (!items.length) {
        elements.list.append(this.node("p", this.resolved.length ? copy.empty.filtered : copy.empty.resolved, "asks-empty"));
        return;
      }
      const section = this.node("section", "", "ask-group");
      for (const ask of items) {
        const row = this.buildResolvedRow(ask);
        row.append(...this.reopenControls(ask));
        section.append(row);
      }
      elements.list.append(section);
    }
    reopenControls(ask) {
      if (!this.reopenEnabled || ask.resolution !== "dismissed") return [];
      const error = this.node("p", "", "ask-row-error");
      error.setAttribute("role", "alert");
      error.hidden = true;
      const button = this.button("Reopen", () => this.reopen(ask, {controls: [button], error}), "quiet");
      button.setAttribute("aria-label", "Reopen: " + splitQuestion(ask.question).title);
      return [button, error];
    }
    async reopen(ask, record) {
      const saved = await this.attempt(ask, record,
        () => this.api("asks/" + encodeURIComponent(ask.id) + "/reopen", {}), {keepsInput: false});
      if (!saved) {
        if (record.error.isConnected === false && record.error.textContent) this.fail(record.error.textContent);
        return;
      }
      ++this.sequence;
      this.resolved = this.resolved.filter(item => item.id !== ask.id);
      this.open = [...this.open.filter(item => item.id !== ask.id), {...ask, ...saved, snoozed: false}];
      this.render();
      if (this.visible) this.tabs.get(this.section)?.tab.focus?.();
      await this.refresh();
    }
    async resolve(ask, body, record) {
      const saved = await this.submit(ask, record, "asks/" + encodeURIComponent(ask.id), body);
      if (!saved) return;
      this.open = this.open.filter(item => item.id !== ask.id);
      if (this.resolvedLoaded) this.resolved = [{...ask, ...saved, stale: false, overdue: false, snoozed: false}, ...this.resolved];
      this.render();
    }
    async snooze(ask, until, record) {
      const saved = await this.submit(ask, record, "asks/" + encodeURIComponent(ask.id) + "/snooze", {until});
      if (!saved) return;
      this.open = this.open.map(item => item.id === ask.id
        ? {...item, snoozed_until: saved.snoozed_until, snoozed: saved.snoozed_until != null} : item);
      this.render();
    }
    /* Send the user's own words to the asking conversation as their message. The ask stays open and shows the reply. */
    async reply(ask, text, record) {
      const sent = await this.attempt(ask, record, async () => {
        if (this.threadInfo?.(ask.session_id)?.browser_session === false) throw new Error(copy.reply.external);
        // The same text sent again after an unconfirmed attempt must not arrive twice.
        if (record.replyAttempt?.text !== text) record.replyAttempt = {text, id: this.requestId()};
        await this.api("sessions/" + encodeURIComponent(ask.session_id) + "/messages",
          {message: copy.reply.reference(ask) + text, requestId: record.replyAttempt.id});
        return true;
      });
      if (!sent) return;
      record.replyAttempt = null;
      for (const control of record.controls) control.disabled = false;
      record.input.value = "";
      record.sync();
      this.replies.set(ask.id, {text, at: new Date(this.clock()).toISOString()});
      this.saveReplies();
      this.render();
      this.messageSent?.(ask.session_id);
      if (!this.replyRecords) return;
      try {
        const saved = await this.api("asks/" + encodeURIComponent(ask.id) + "/reply", {text});
        this.open = this.open.map(item => item.id === ask.id
          ? {...item, reply_text: saved.reply_text, replied_at: saved.replied_at} : item);
        this.render();
      } catch { /* The reply reached the agent. This browser's own mark stands in for the record. */ }
    }
    /* Continue in the asking conversation, with the ask named in the message being written. */
    async converse(ask, text, record) {
      const reference = copy.reply.reference(ask) + text;
      if (!this.compose) return this.openThread(ask.session_id);
      // The typed text moves to the conversation's draft only when that draft took it.
      if (await this.compose(ask.session_id, reference)) { record.input.value = ""; record.sync(); }
    }
    /* The user's last reply to an open ask: the backend's record where it keeps one, else this browser's. */
    replyOf(ask) {
      if (ask.replied_at) return {text: ask.reply_text || "", at: ask.replied_at};
      return this.replies.get(ask.id) || null;
    }
    loadReplies() {
      try {
        const saved = JSON.parse(this.storage?.getItem(REPLIES_STORAGE_KEY) || "{}");
        return new Map(Object.entries(saved).map(([id, mark]) => [Number(id), mark])
          .filter(([id, mark]) => Number.isInteger(id) && typeof mark?.text === "string" && typeof mark?.at === "string"));
      } catch { return new Map(); }
    }
    saveReplies() {
      try { this.storage?.setItem(REPLIES_STORAGE_KEY, JSON.stringify(Object.fromEntries(this.replies))); }
      catch { /* The mark lasts for this page when storage is unavailable. */ }
    }
    /* A reply is kept only while its ask is open. */
    forgetReplies() {
      const open = new Set(this.open.map(ask => ask.id));
      const closed = [...this.replies.keys()].filter(id => !open.has(id));
      if (!closed.length) return;
      for (const id of closed) this.replies.delete(id);
      this.saveReplies();
    }
  }

  /* A conversation's own asks: the open ones above its composer with the view's controls, and its
     resolutions in the side panel. It shows the view's data and resolves through the view. */
  class ThreadAsksView extends AskRows {
    constructor({document, source, element, history, onError}) {
      super();
      Object.assign(this, {document, source, element, history, onError});
      this.thread = null;
      this.records = new Map();
      this.signature = null;
      this.historySignature = null;
      // This conversation's open asks at the last render, to notice one resolved elsewhere.
      this.shown = new Set();
      // What the user folded or unfolded, by thread, until the page reloads.
      this.choices = new Map();
      // The ask shown in full in the open conversation.
      this.full = null;
      if (element) this.setup();
    }
    get legacy() { return this.source.legacy; }
    get clock() { return this.source.clock; }
    get copyText() { return this.source.copyText; }
    get navigate() { return this.source.navigate; }
    fail(error) { this.onError?.(error); }
    resolve(ask, body, record) { return this.source.resolve(ask, body, record); }
    snooze(ask, until, record) { return this.source.snooze(ask, until, record); }
    reply(ask, text, record) { return this.source.reply(ask, text, record); }
    converse(ask, text, record) { return this.source.converse(ask, text, record); }
    replyOf(ask) { return this.source.replyOf(ask); }
    setup() {
      const {element} = this;
      element.setAttribute("aria-label", copy.thread.label);
      this.list = this.node("div", "", "thread-asks-list");
      this.list.id = "thread-asks-open";
      this.toggle = this.button("", () => this.fold(), "thread-asks-toggle thread-asks-open");
      this.toggle.setAttribute("aria-controls", this.list.id);
      this.caret = this.node("span", "", "thread-asks-caret"); this.caret.setAttribute("aria-hidden", "true");
      this.summary = this.node("span", "");
      this.blocking = this.node("span", "", "ask-flag-urgent");
      // Folded, the line names the first ask, so the user knows what waits without unfolding.
      this.first = this.node("span", "", "thread-asks-first");
      this.toggle.append(this.caret, this.summary, this.blocking, this.first);
      element.replaceChildren(this.toggle, this.list);
      this.holdEditingHeight();
      this.render();
    }
    /* On a phone the strip grows while one of its text fields has focus. A press elsewhere in the strip
       moves focus to its target and would shrink the strip under the pointer before release, so the
       press keeps the editing height until it ends and the click lands where it started. */
    holdEditingHeight() {
      const {element, document} = this, view = document.defaultView;
      if (!view?.AbortController) return;
      element.addEventListener("pointerdown", () => {
        const active = document.activeElement;
        if (!element.contains(active) || !active.matches?.(EDITING_FIELD)) return;
        element.classList.add("thread-asks-held");
        const pressed = new view.AbortController();
        const release = () => {
          pressed.abort();
          view.requestAnimationFrame(() => element.classList.remove("thread-asks-held"));
        };
        for (const type of ["pointerup", "pointercancel"]) view.addEventListener(type, release, {capture: true, signal: pressed.signal});
      }, {capture: true});
    }
    /* Show the asks of one conversation, or of none. */
    setThread(thread) {
      thread = thread || null;
      if (thread === this.thread) return Promise.resolve();
      this.thread = thread;
      this.full = null;
      this.records.clear();
      this.shown = new Set();
      this.signature = null;
      this.render();
      // Nothing else keeps the resolved log current, and it changes rarely.
      const {source} = this;
      const due = source.clock() - (source.resolvedReadAt ?? -Infinity) >= RESOLVED_REREAD_MILLISECONDS;
      return thread && this.history && due ? source.readResolved() : Promise.resolve();
    }
    fold() {
      this.choices.set(this.thread, {...this.choices.get(this.thread), open: !this.expanded()});
      this.render();
      if (this.expanded()) this.element.scrollTop = 0;
    }
    /* One open ask is shown in full: the one the user opened, else the one already in full, else
       the first in order. The rest show their title and meta line. */
    unfolded(asks) {
      const choice = this.choices.get(this.thread);
      const listed = id => asks.some(ask => ask.id === id);
      if (choice && "ask" in choice && (choice.ask == null || listed(choice.ask))) return choice.ask;
      return listed(this.full) ? this.full : asks[0]?.id ?? null;
    }
    unfold(ask) {
      const choice = this.choices.get(this.thread) || {};
      choice.ask = this.unfolded(this.openAsks()) === ask.id ? null : ask.id;
      this.choices.set(this.thread, choice);
      this.render();
    }
    /* The strip starts unfolded while an ask waits, and folded when every ask is snoozed. */
    expanded() {
      const choice = this.choices.get(this.thread)?.open;
      return choice != null ? choice : this.openAsks().some(ask => !this.isSnoozed(ask));
    }
    /* Blocking first, then overdue, then oldest first; snoozed asks last. */
    openAsks() {
      if (!this.thread) return [];
      const rank = ask => this.isSnoozed(ask) ? 3 : ask.blocking ? 0 : ask.overdue ? 1 : 2;
      return this.source.open.filter(ask => ask.session_id === this.thread)
        .sort((a, b) => rank(a) - rank(b) || b.age_seconds - a.age_seconds || a.id - b.id);
    }
    /* This conversation's resolutions, newest first, as the resolved log lists them. */
    resolvedAsks() {
      if (!this.thread || this.legacy) return [];
      return this.source.resolved.filter(ask => ask.session_id === this.thread);
    }
    render() {
      this.renderHistory();
      const {element, source} = this;
      if (!element) return;
      const asks = this.openAsks();
      // An ask that left the open list and is not in the log was resolved elsewhere: reread the log.
      const ids = new Set(asks.map(ask => ask.id)), logged = new Set(source.resolved.map(ask => ask.id));
      const departed = this.history && [...this.shown].some(id => !ids.has(id) && !logged.has(id));
      this.shown = ids;
      if (departed) source.readResolved().catch(error => this.fail(error));
      // With nothing open, nothing about asks sits above the composer.
      element.hidden = !asks.length;
      if (element.hidden) {
        this.records.clear();
        this.signature = null;
        this.list.replaceChildren();
        return;
      }
      const waiting = asks.filter(ask => !this.isSnoozed(ask)), blocking = waiting.filter(ask => ask.blocking).length;
      const expanded = this.expanded();
      this.list.hidden = !expanded;
      this.summary.textContent = waiting.length ? copy.thread.waiting(waiting.length) : copy.thread.snoozed(asks.length);
      // Unfolded, the rows carry the Blocking flag and their titles; folded, the line has to.
      this.blocking.textContent = blocking && !expanded ? copy.thread.blocking(blocking) : "";
      this.blocking.hidden = !this.blocking.textContent;
      this.first.textContent = waiting.length && !expanded ? splitQuestion(waiting[0].question).title : "";
      this.first.hidden = !this.first.textContent;
      this.toggle.setAttribute("aria-expanded", String(expanded));
      this.caret.textContent = expanded ? "▾" : "▸";
      this.caret.dataset.open = String(expanded);
      // The ask in full stays in place while the conversation is open, even when a more urgent one arrives mid-answer.
      const full = this.full = this.unfolded(asks);
      const live = new Set();
      for (const ask of asks) {
        const key = ask.id + ":" + this.isSnoozed(ask);
        live.add(key);
        if (!this.records.has(key)) {
          this.records.set(key, this.buildRow(ask, {snoozed: this.isSnoozed(ask), thread: false, fold: item => this.unfold(item)}));
        }
        const record = this.records.get(key);
        record.update(ask);
        record.fold(ask.id !== full);
      }
      for (const key of [...this.records.keys()]) if (!live.has(key)) this.records.delete(key);
      // Reuse rows across refreshes so a typed reply, focus and selection survive.
      const signature = [this.thread, this.legacy, [...live].join(",")].join("|");
      if (signature === this.signature) return;
      this.signature = signature;
      const active = this.document.activeElement;
      const selectionStart = active?.selectionStart, selectionEnd = active?.selectionEnd;
      this.list.replaceChildren(...[...live].map(key => this.records.get(key).element));
      if (active && this.list.contains?.(active)) {
        active.focus?.();
        if (selectionStart != null) active.setSelectionRange?.(selectionStart, selectionEnd);
      }
    }
    /* The conversation's resolutions, in its side panel with the thread's other context. */
    renderHistory() {
      const {history} = this;
      if (!history) return;
      const log = this.resolvedAsks(), now = this.clock();
      const signature = this.thread + "|" + this.source.reopenEnabled + "|" + log.map(ask => ask.id + ":" + ask.resolution + ":" + ask.resolved_at).join(",");
      if (signature === this.historySignature) return;
      this.historySignature = signature;
      history.hidden = !log.length;
      if (!log.length) { history.replaceChildren(); return; }
      const items = log.slice(0, THREAD_HISTORY_ROWS).map(ask => {
        const item = this.node("div", "", "thread-asks-history-item");
        const title = this.node("p", "", "thread-asks-history-title");
        title.append(this.node("strong", splitQuestion(ask.question).title));
        const outcome = this.node("p", [copy.resolved[ask.resolution] || ask.resolution, copy.kinds[ask.kind] || ask.kind,
          formatMoment(ask.resolved_at, now)].filter(Boolean).join(" · "), "thread-asks-history-outcome");
        item.append(title, outcome);
        if (ask.values != null) item.append(structuredAskValues(this.document, ask.fields, ask.values));
        for (const [label, text] of [["Answer", ask.values != null ? null : ask.answer], ["Note", ask.note]]) {
          if (!text) continue;
          const line = this.node("p", "", "thread-asks-history-text");
          line.append(this.node("span", label, "ask-label"), this.node("span", text));
          item.append(line);
        }
        item.append(...this.source.reopenControls(ask));
        return item;
      });
      history.replaceChildren(this.node("h3", copy.thread.history), ...items);
      if (log.length > THREAD_HISTORY_ROWS) {
        history.append(this.node("p", copy.thread.earlier(log.length - THREAD_HISTORY_ROWS), "thread-asks-history-outcome"));
      }
    }
  }

  /* Workspace entry: the sidebar count, the dialog, the refresh cycle while it is open, the count
     on the navigation toggle, and the open conversation's strip. */
  class AsksUI {
    constructor({document, api, view = globalThis, navigate, onError, copyText, clock, kinds, replyRecords, reopenEnabled,
                 openComposer, threadInfo, messageSent, storage, requestId}) {
      Object.assign(this, {document, api, view, navigate, onError, openComposer});
      const $ = id => document.getElementById(id);
      this.entry = $("open-asks-view");
      this.label = $("asks-entry-label");
      this.badge = $("asks-count");
      // While the navigation is closed its entry is out of sight, so the toggle carries the count.
      this.toggle = $("menu-toggle");
      this.toggleBadge = $("asks-toggle-count");
      this.shortcut = $("open-asks");
      this.dialog = $("asks-dialog");
      if (this.label) this.label.textContent = copy.viewName;
      this.shortcut?.setAttribute("aria-label", copy.viewName);
      this.viewer = new AsksView({document, api,
        openThread: id => this.follow("agentcoord://thread/" + encodeURIComponent(id)),
        navigate: url => this.follow(url), close: () => this.dialog.close(),
        copyText: copyText || (text => view.navigator.clipboard.writeText(text)),
        compose: (thread, text) => this.compose(thread, text), threadInfo, messageSent, storage, reopenEnabled,
        ...(requestId ? {requestId} : {}), ...(clock ? {clock} : {})});
      this.viewer.replyRecords = replyRecords === true;
      // The workspace already knows whether its backend predates kinds; opening the view asks again.
      if (kinds === false) this.viewer.setLegacy(true);
      this.thread = new ThreadAsksView({document, source: this.viewer, element: $("thread-asks"),
        history: $("thread-asks-history"), onError});
      const render = this.viewer.render.bind(this.viewer);
      // Every change to the list, including an in-place resolution, also moves the counts and the strip.
      this.viewer.render = () => { render(); this.updateBadge(); this.thread.render(); };
      for (const control of [this.entry, this.shortcut]) {
        if (control) control.onclick = event => { event?.preventDefault?.(); return this.open(); };
      }
      this.dialog.addEventListener?.("close", () => this.closed());
      this.updateBadge();
    }
    get items() { return this.viewer.open; }
    hydrate(asks, options) {
      this.viewer.hydrate(asks, options);
      if (options?.threadId) return this.showThread(options.threadId);
    }
    refresh() { return this.viewer.refresh(); }
    /* Show one conversation's asks in its strip; no thread hides the strip. */
    showThread(thread) { return this.thread.setThread(thread); }
    updateBadge() {
      // Snoozed asks are out of the open list until their time.
      const {open: count, blocking} = this.viewer.counts();
      for (const badge of [this.badge, this.toggleBadge]) {
        if (!badge) continue;
        badge.hidden = !count;
        badge.textContent = count ? String(count) : "";
        badge.classList?.toggle("asks-count-blocking", blocking > 0);
      }
      const title = copy.entryTitle(count, blocking);
      for (const control of [this.entry, this.shortcut]) if (control) control.title = title;
      this.entry?.setAttribute("aria-label", count ? copy.viewName + ": " + title : copy.viewName);
      // The toggle keeps its own name; the count is its description.
      if (count) this.toggle?.setAttribute("aria-description", title);
      else this.toggle?.removeAttribute("aria-description");
    }
    async open() {
      const backdrop = this.document.getElementById("sidebar-backdrop");
      if (backdrop && !backdrop.hidden) backdrop.click();
      this.viewer.setVisible(true);
      if (this.dialog && !this.dialog.open) this.dialog.showModal();
      this.view.clearInterval?.(this.timer);
      this.timer = this.view.setInterval?.(() => {
        if (!this.document.hidden && !globalThis.agentCoordEventsConnected && !this.view?.agentCoordEventsConnected) {
          this.refresh();
        }
      }, REFRESH_MILLISECONDS);
      try {
        // A backend from before kinds serves this view until its update is applied.
        const config = await this.api("config");
        this.viewer.setLegacy(!config.askKinds);
        this.viewer.replyRecords = config.askReplies === true;
        this.viewer.reopenEnabled = config.askReopen === true;
      } catch (error) { this.onError?.(error); }
      await this.refresh();
    }
    follow(url) {
      this.dialog.close();
      Promise.resolve(this.navigate(url)).catch(this.onError);
    }
    /* Open a conversation and put text in its message draft. False when its draft cannot take text. */
    async compose(thread, text) {
      if (this.dialog.open) this.dialog.close();
      const input = await this.openComposer?.(thread);
      if (!input) return false;
      addToDraft(input, text, this.view);
      return true;
    }
    closed() {
      this.view.clearInterval?.(this.timer);
      this.viewer.setVisible(false);
      const visible = this.entry?.getClientRects?.().length;
      (visible ? this.entry : this.document.getElementById("menu-toggle"))?.focus?.({preventScroll: true});
      this.refresh();
    }
  }

  const exported = {structuredAskForm, structuredAskValues, AsksUI, AsksView, ThreadAsksView, AsksCopy: copy, addToDraft, formatAge, formatEffort, snoozeUntil, openGroups, linkTarget, splitQuestion, isLong};
  if (typeof module !== "undefined") module.exports = exported;
  globalThis.AsksUI = AsksUI;
})();
