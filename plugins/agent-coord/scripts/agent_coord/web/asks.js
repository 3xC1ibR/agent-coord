"use strict";
/* Asks in the workspace: the sidebar entry and count, the view where the user resolves them, and the
   Inspector that shows a conversation's own asks. Everything loads from this one established URL, so an
   older backend can serve it before its update. */
(() => {
  // Display copy. The view's name and wording are defaults the owner may change: change them here only.
  const copy = {
    viewName: "Queue",
    response: "Respond to ",
    draft: "Draft",
    other: "Other requests",
    navigation: "↑ ↓ Move between asks · → Respond",
    custom: "Custom answer or note…",
    optionHint: "Enter sends your answer. Pick a choice to attach this as a note. Shift+Enter discusses in thread.",
    note: "Optional note…",
    decisionKinds: {choice: "Choice", question: "Question", structured: "Form"},
    actionHint: label => "Enter: " + label + " · Shift+Enter discusses in thread",
    sections: {open: "Open", snoozed: "Snoozed", resolved: "Resolved"},
    kinds: {decision: "Decision", action: "Action", approval: "Approval", review: "Review", request: "Request"},
    // The control that records each resolution, and how a recorded resolution reads.
    resolve: {answered: "Answer", done: "Mark done", not_done: "Not done", approved: "Approve", declined: "Decline",
      accepted: "Accept", changes_requested: "Request changes", granted: "Grant", dismissed: "Dismiss"},
    resolved: {answered: "Answered", done: "Done", not_done: "Not done", approved: "Approved", declined: "Declined",
      accepted: "Accepted", changes_requested: "Changes requested", granted: "Granted", dismissed: "Dismissed"},
    groups: {blocking: "Blocking", overdue: "Overdue", unassigned: "No project"},
    empty: {
      open: "No open asks.",
      snoozed: "No snoozed asks.",
      resolved: "No resolved asks yet.",
      filtered: "No resolved asks match these filters.",
    },
    legacyNotice: "Showing decisions only. Kinds, notes, snooze, dismissal and the resolved log appear once the backend update is applied.",
    thread: {
      open: count => count + " open",
      position: (index, count, waiting) => (index + 1) + " of " + count + " · " + waiting + " open",
      empty: "There are no asks in this conversation.",
      failed: "Asks couldn’t be refreshed. Open Queue to try again.",
      noMore: count => count + " earlier in the Queue.",
      customAnswerLabel: "Custom answer",
      alternative: "Or write your own answer",
      choiceNote: "Optional note for this choice",
      optionNote: "Optional note",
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
      vacant: "This ask's role has no holder, so a reply cannot reach anyone. Choose a resolution; the next holder receives it.",
      /* How a reply names its ask to the agent: number, title and that it is still open. */
      reference(ask) {
        const title = splitQuestion(ask.question).title;
        const short = title.length > REPLY_TITLE_CHARACTERS ? title.slice(0, REPLY_TITLE_CHARACTERS - 1).trimEnd() + "…" : title;
        return "Re ask #" + ask.id + " \"" + short + "\" (still open): ";
      },
    },
    vacantRole: "No holder: the next holder of this role receives the resolution.",
    entryTitle(count, blocking) {
      if (!count) return this.viewName;
      return count + (count === 1 ? " ask" : " asks") + " waiting for you" + (blocking ? " · " + blocking + " blocking" : "");
    },
  };
  const SECTIONS = ["open", "snoozed", "resolved"];
  const SNOOZE_CHOICES = [["hour", "In 1 hour"], ["three_hours", "In 3 hours"], ["tomorrow", "Tomorrow at 9 AM"], ["week", "In 7 days at 9 AM"]];
  const REFRESH_MILLISECONDS = 5000;
  // The resolved log changes rarely, so a conversation rereads it at most this often.
  const RESOLVED_REREAD_MILLISECONDS = 60000;
  const LONG_TEXT_CHARACTERS = 240, LONG_TEXT_LINES = 3;
  // A reply quotes this much of its ask's title.
  const REPLY_TITLE_CHARACTERS = 120;
  // The conversation that owns an ask now: its asker, or the current holder of the role that filed it (null
  // while the role has none). Backends before role ownership send no owner, and their asks stay with the asker.
  const ownerOf = ask => ask.owner_session_id === undefined ? ask.session_id : ask.owner_session_id;
  // Where this browser keeps the user's last reply to each open ask, for a backend that does not record it.
  const REPLIES_STORAGE_KEY = "agent-coord.ask-replies";
  // A conversation's side panel lists this many of its resolutions; the rest are in the view.
  const THREAD_HISTORY_ROWS = 10;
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
    const element = node("div", null, "ask-fields"), controls = [], checks = [], requiredLabels = [];
    for (const [index, field] of fields.entries()) {
      const key = field.id, kind = field.type === "bool" ? "boolean" : field.type;
      if (!Object.hasOwn(values, key)) Object.defineProperty(values, key, {value: field.default ?? null, writable: true, enumerable: true, configurable: true});
      const name = field.label || field.name || key;
      const section = node("div", null, "ask-field"), label = node("label", name + (field.required ? " *" : ""));
      if (field.required) requiredLabels.push({label, name});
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
    return {element, controls, values, requiredLabels, validate() {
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

  // Older Queue responses may omit the server's list of allowed outcomes.
  const queueResolutions = {
    action: ["done", "not_done", "dismissed"],
    approval: ["approved", "declined", "dismissed"],
    review: ["accepted", "changes_requested", "dismissed"],
    request: ["granted", "declined", "dismissed"],
  };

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
      const owner = ownerOf(ask);
      if (!owner) {
        const role = this.node("span", ask.thread_title, "ask-thread");
        role.title = copy.vacantRole;
        return role;
      }
      const thread = this.button(ask.thread_title, () => this.openThread(owner), "ask-thread");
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
    /* The Queue names the asking thread. Its conversation Inspector shows the full rationale
       and lets the user select a preset answer before submitting it. */
    buildRow(ask, {snoozed: snoozedSection = false, grouped = false, thread = true, draft} = {}) {
      const element = this.node("article", "", "ask-row");
      element.dataset.id = String(ask.id);
      element.dataset.kind = ask.kind || "decision";
      const body = thread ? element : this.node("div", "", "ask-inspector-body");
      const head = this.node("div", "", "ask-head");
      const heading = this.heading(ask);
      head.append(heading.title);
      const meta = this.node("p", "", "ask-meta");
      const age = this.node("span", "", "ask-age");
      const blocking = this.node("span", copy.groups.blocking, "ask-flag ask-flag-urgent");
      const stale = this.node("span", "", "ask-flag ask-flag-attention");
      const due = this.node("span", "", "ask-flag");
      const snoozed = this.node("span", "", "ask-flag");
      // In a conversation the meta line reads in priority order: Blocking leads, separated by dots.
      if (!thread) meta.append(blocking);
      const status = thread ? this.node("span", "", "ask-status") : meta;
      status.append(this.node("span", copy.kinds[ask.kind || "decision"] || (thread && copy.decisionKinds[ask.kind]) || ask.kind, "ask-kind"));
      const effort = formatEffort(ask.effort_minutes);
      if (effort) status.append(this.node("span", (thread ? "takes about " : "about ") + effort, "ask-effort"));
      if (thread) {
        const origin = this.node("span", "", "ask-origin");
        const project = ask.project_label || ask.project_name;
        if (project && project !== ask.thread_title) origin.append(this.node("span", project, "ask-project"));
        origin.append(this.threadControl(ask));
        meta.append(origin, status);
      }
      status.append(age, ...(thread ? [blocking] : []), stale, due, snoozed);
      // The link is where the user starts, so it sits with the title's meta, not at the far edge.
      const link = this.linkControl(ask);
      if (link) meta.append(link);
      if (thread) {
        const source = this.node("div", "", "ask-source");
        source.append(meta);
        body.append(head, source);
      } else body.append(head, meta);
      if (thread) body.append(...heading.detail);
      if (ask.unblocks) {
        const unblocks = this.node("p", "", "ask-unblocks");
        unblocks.append(this.node("span", "Unblocks", "ask-label"), this.node("span", ask.unblocks));
        body.append(unblocks);
      }
      if (thread) {
        if (ask.context) body.append(...this.passage(ask.context, "ask-context"));
      } else {
        const detail = splitQuestion(ask.question).detail;
        if (detail) body.append(this.node("p", detail, "ask-detail"));
        if (ask.context) body.append(this.node("p", ask.context, "ask-context"));
      }

      const legacy = this.legacy;
      const kind = ask.kind || "decision";
      const resolutions = ask.resolutions ?? (thread && queueResolutions[kind] || ["answered", "dismissed"]);
      const decision = kind === "decision" || thread && Object.hasOwn(copy.decisionKinds, kind);
      const canResolve = decision ? kind !== "decision" || resolutions.includes("answered")
        : resolutions.some(value => value !== "dismissed");
      const form = this.node("form", "", "ask-resolve" + (ask.fields?.length ? " ask-resolve-structured" : ""));
      // The asks view can open over the conversation that shows the same ask; distinct prefixes keep field IDs unique.
      const structured = ask.fields?.length
        ? structuredAskForm(this.document, ask.fields, draft?.values ?? {}, {prefix: (thread ? "ask-" : "thread-ask-") + ask.id}) : null;
      if (structured) { form.noValidate = true; (thread ? form : body).append(structured.element); }
      // A structured decision without preset options has no other resolution: Answer commits its
      // fields, so it is the row's primary action even while the optional note is empty.
      const commitsFields = Boolean(structured) && decision && !(ask.options || []).length;
      // Every ask takes a reply in the user's own words. The same text is the note when a resolution is chosen.
      const input = this.node("input", "", "ask-note"); input.type = "text"; input.maxLength = 4000;
      input.placeholder = copy.reply.placeholder;
      if (draft) input.value = draft.text;
      input.setAttribute("aria-label", copy.reply.label + ": " + ask.question);
      const send = this.node("button", copy.reply.send, "ask-send" + (decision ? " primary" : "")); send.type = "submit";
      send.title = copy.reply.sendTitle;
      const reply = this.node("div", "", "ask-reply");
      const responseLabel = !thread && this.node("label", "", "ask-response-label");
      if (responseLabel) {
        input.id = "thread-ask-note-" + ask.id;
        responseLabel.htmlFor = input.id;
        reply.append(responseLabel);
      }
      reply.append(input, send);
      const hint = this.node("p", copy.reply.hint, "ask-hint"); hint.hidden = true;
      // What the user last replied, while the ask stays open.
      const replied = this.node("p", "", "ask-unblocks ask-replied");
      const repliedWhen = this.node("span", "", "ask-label"), repliedText = this.node("span", "");
      replied.append(repliedWhen, repliedText);
      const error = this.node("p", "", "ask-row-error"); error.setAttribute("role", "alert"); error.hidden = true;
      const controls = [input, send, ...(structured?.controls || [])];
      const record = {element, controls, error, input};
      const text = () => input.value.trim();
      const note = () => text() ? {note: text()} : {};
      let selectedOption = !thread && decision && ask.options?.includes(draft?.option) ? draft.option : undefined;
      const optionControls = new Map();
      record.sync = () => {
        hint.hidden = !thread || !text();
        record.updateDraft?.();
        if (!thread || decision) send.disabled = this.pending.has(ask.id) || !(text() || selectedOption != null || commitsFields);
      };
      input.oninput = record.sync;
      const fieldValues = () => structured ? {values: {...structured.values}} : {};
      const resolveWith = resolution => () => {
        if (resolution !== "dismissed" && structured && !structured.validate()) return;
        return this.resolve(ask, {resolution, ...note(), ...(resolution === "dismissed" ? {} : fieldValues())}, record);
      };
      const submitAnswer = () => {
        if (thread && (!canResolve || (decision && !text() && !commitsFields))) {
          input.focus?.();
          return;
        }
        if (selectedOption != null) {
          if (structured && !structured.validate()) return;
          return this.resolve(ask, legacy ? {option: selectedOption}
            : {resolution: "answered", option: selectedOption, ...note(), ...fieldValues()}, record);
        }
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
      const requiresOutcome = !thread && !decision && (structured || !resolutions.includes("answered"));
      // Enter and the primary Answer button resolve decisions directly.
      form.onsubmit = event => {
        event?.preventDefault?.();
        // A note in either Inspector presentation must not authorize an outcome.
        if (requiresOutcome) {
          entry.children[0]?.focus();
          return;
        }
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
        if (!thread) choices.setAttribute("role", "group");
        if (!thread) choices.setAttribute("aria-label", "Answer options");
        for (const option of thread && !canResolve ? [] : ask.options || []) {
          const choice = this.button(option, () => {
            if (thread && structured && !structured.validate()) return;
            if (thread) return this.resolve(ask,
              legacy ? {option} : {resolution: "answered", option, ...note(), ...fieldValues()}, record);
            selectedOption = selectedOption === option ? undefined : option;
            for (const [value, control] of optionControls) control.setAttribute("aria-pressed", String(selectedOption === value));
            record.updateLabel();
            record.sync();
          }, "ask-option");
          if (!thread) {
            choice.setAttribute("aria-pressed", String(selectedOption === option));
            // The backend stores option strings. Preserve the exact selection even when displaying
            // an explicit recommendation marker separately from its label.
            const marked = option.match(/^Recommended:\s*(.+)$/i) || option.match(/^(.+?)\s*\(recommended\)$/i);
            if (marked) {
              choice.textContent = "";
              choice.append(this.node("span", marked[1]), this.node("span", "Recommended", "ask-recommended"));
            }
            optionControls.set(option, choice);
          }
          controls.push(choice); choices.append(choice);
        }
      } else {
        const [affirm, ...others] = resolutions.filter(resolution => resolution !== "dismissed");
        if (affirm) {
          const primary = this.button(copy.resolve[affirm] || affirm, resolveWith(affirm), "ask-affirm");
          if (thread) hint.textContent = copy.actionHint(primary.textContent);
          controls.push(primary); entry.append(primary);
        }
        for (const resolution of others) {
          const other = this.button(copy.resolve[resolution] || resolution, resolveWith(resolution), "quiet");
          controls.push(other); entry.append(other);
        }
      }
      if (structured && (thread || !choices.children.length)) {
        input.placeholder = "Optional note…"; input.setAttribute("aria-label", "Optional note");
      }
      if (thread) form.append(reply, hint);
      else {
        if (decision && choices.children.length) body.append(choices);
        body.append(replied);
        form.append(body);
      }
      // A role without a holder has no conversation to discuss the ask in.
      let converse;
      if (ownerOf(ask)) {
        const discuss = () => text() ? this.reply(ask, text(), record) : this.converse(ask, "", record);
        converse = this.button(copy.reply.converse,
          discuss, "ask-text-control");
        converse.setAttribute("aria-label", thread ? copy.reply.converse : copy.reply.converseHere);
        converse.title = thread ? copy.reply.converseTitle : copy.reply.converseHereTitle;
        controls.push(converse); later.append(converse);
      }
      if (legacy) {
        // Snooze and dismissal need the updated backend.
      } else if (snoozedSection) {
        const show = this.button("Show now", () => this.snooze(ask, null, record), "ask-text-control");
        controls.push(show); later.append(show);
      } else if (!thread) {
        const choices = this.node("div", "", "ask-snooze-choices"); choices.hidden = true;
        choices.setAttribute("role", "group"); choices.setAttribute("aria-label", "Snooze until");
        choices.id = "ask-snooze-choices-" + ask.id;
        const destinations = new Map();
        const view = this.document.defaultView;
        let refresh;
        const updateTimes = () => {
          const now = this.clock();
          const today = new Date(now).toDateString();
          let dateChanged = false;
          for (const [value, {day, time}] of destinations) {
            const date = new Date(snoozeUntil(value, now) * 1000);
            time.textContent = date.toLocaleTimeString(undefined, {hour: "numeric", minute: "2-digit"});
            const label = date.toDateString() === today ? "" :
              date.toLocaleDateString(undefined, {weekday: "short", month: "short", day: "numeric"});
            if (day.textContent !== label) {
              day.textContent = label;
              dateChanged = true;
            }
          }
          if (this.sheet || refresh == null || dateChanged) record.positionOptions?.();
          // Only an open picker needs a clock. Align updates to local minute changes.
          if (later.matches?.(":popover-open")) refresh = view.setTimeout(updateTimes, 60000 - now % 60000);
        };
        // Touch browsers can defer :active until release. Leave activation to the native click.
        let pressed;
        const clearPress = () => {
          if (pressed) delete pressed.dataset.pressed;
          pressed = null;
        };
        later.addEventListener("pointerdown", event => {
          if (choices.hidden || event.pointerType !== "touch" || !event.isPrimary) return;
          const button = event.target.closest("button");
          if (!button || button.disabled) return;
          pressed = button;
          pressed.dataset.pressed = "";
        });
        for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
          later.addEventListener(type, event => { if (event.isPrimary) clearPress(); });
        }
        const updateSnoozeDraft = () => {
          const isNote = requiresOutcome || selectedOption != null || commitsFields;
          const description = !choices.hidden && text() ? (isNote ? "Note stays unsent" : "Answer stays unsent") : null;
          if (snooze.getAttribute("aria-description") === description) return;
          for (const element of [snooze, choices]) {
            if (description) element.setAttribute("aria-description", description);
            else element.removeAttribute("aria-description");
          }
        };
        const setPicker = open => {
          clearPress();
          if (refresh != null) { view.clearTimeout(refresh); refresh = null; }
          for (const child of later.children) child.hidden = open && child !== snooze && child !== choices;
          choices.hidden = !open;
          if (!open) delete later.dataset.shortRows;
          snooze.textContent = open ? "Snooze" : "Snooze…";
          snooze.setAttribute("aria-label", open ? "Snooze, back to more options" : "Snooze: " + ask.question);
          snooze.setAttribute("aria-expanded", String(open));
          updateSnoozeDraft();
          if (open) updateTimes();
        };
        const snooze = this.button("Snooze…", () => {
          setPicker(choices.hidden);
          if (choices.hidden) record.positionOptions?.();
        }, "ask-text-control ask-snooze-toggle");
        snooze.setAttribute("aria-controls", choices.id);
        for (const [value, label] of SNOOZE_CHOICES) {
          const duration = value === "week" ? "In 7 days" : value === "tomorrow" ? "Tomorrow" : label;
          const choice = this.button(duration, () => this.snooze(ask, snoozeUntil(value, this.clock()), record), "ask-text-control");
          const destination = this.node("span", "", "ask-snooze-time");
          const day = this.node("span"), time = this.node("span");
          destinations.set(value, {day, time});
          destination.append(day, time);
          choice.append(destination);
          controls.push(choice); choices.append(choice);
        }
        record.updateSnoozeDraft = updateSnoozeDraft;
        setPicker(false);
        later.addEventListener("beforetoggle", () => setPicker(false));
        controls.push(snooze); later.append(snooze, choices);
      } else {
        const select = this.node("select", "", "ask-snooze");
        select.setAttribute("aria-label", "Snooze: " + ask.question);
        const placeholder = this.node("option", "Snooze"); placeholder.value = "";
        select.append(placeholder, ...SNOOZE_CHOICES.map(([value, label]) => {
          const option = this.node("option", label); option.value = value; return option;
        }));
        select.onchange = () => {
          const until = snoozeUntil(select.value, this.clock());
          select.value = "";
          if (until != null) return this.snooze(ask, until, record);
        };
        const picker = this.node("span", "", "ask-snooze-picker");
        picker.append(select);
        const description = this.node("span", "", "ask-snooze-description");
        description.id = "queue-snooze-help-" + ask.id;
        select.setAttribute("aria-describedby", description.id);
        record.updateSnoozeDraft = () => {
          description.textContent = text() ? "Snooze won’t send your draft." : "";
        };
        controls.push(select); later.append(picker, description);
      }
      let dismiss;
      if (!legacy && (!thread || resolutions.includes("dismissed"))) {
        dismiss = this.button(copy.resolve.dismissed, resolveWith("dismissed"), "ask-text-control");
        dismiss.title = "Close this ask without acting on it. The agent is told.";
        dismiss.className += " ask-dismiss";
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
        if (requiresOutcome) {
          send.hidden = true;
          entry.append(more);
        } else reply.append(more);
        input.placeholder = "";
        record.updateLabel = () => {
          // Reuse the same form, validation messages and input focus on a layout change.
          if (structured && record.sheet !== this.sheet) {
            record.sheet = this.sheet;
            for (const {label, name} of structured.requiredLabels) {
              label.textContent = name + (this.sheet ? " (required)" : " *");
            }
          }
          let label = copy.reply.label;
          if (this.sheet && optionControls.size) {
            label = selectedOption == null ? copy.thread.alternative : copy.thread.choiceNote;
          } else if (requiresOutcome || selectedOption != null || commitsFields) {
            label = copy.thread.optionNote;
          } else if (optionControls.size) label = copy.thread.customAnswerLabel;
          if (responseLabel.textContent !== label) responseLabel.textContent = label;
          input.setAttribute("aria-label", label + ": " + ask.question);
        };
        // Shift+Tab can return to the note with the popover still open.
        // Match the trimmed text used by both actions without replacing focused controls.
        const describe = (button, label, description) => {
          if (!button || (button.textContent === label && button.title === description)) return;
          button.textContent = label;
          button.setAttribute("aria-label", label);
          button.setAttribute("aria-description", description);
          button.title = description;
        };
        record.updateDraft = () => {
          record.updateSnoozeDraft?.();
          if (more.getAttribute("aria-expanded") !== "true") return;
          const hasNote = Boolean(text());
          if (hasNote) describe(converse, "Send comment", "Send this message to the thread now and keep the ask open.");
          else if (this.source.compose) describe(converse, "Quote in thread", "Quote the ask in the composer without sending anything.");
          else describe(converse, copy.reply.converse, "Open the thread without sending anything.");
          if (dismiss) describe(dismiss, copy.resolve.dismissed, hasNote
            ? "Close the ask and notify the agent with your note."
            : "Close the ask and notify the agent.");
        };
        const view = this.document.defaultView;
        const closeOptions = () => later.hidePopover();
        record.positionOptions = () => {
          if (!later.matches?.(":popover-open")) return;
          const picking = later.querySelector(".ask-snooze-choices:not([hidden])");
          const gap = parseFloat(view.getComputedStyle(this.document.documentElement).getPropertyValue("--space-2"));
          // The dock ends above the session status strip, including when the strip wraps.
          const dock = picking && !this.sheet ? later.closest("#thread-asks").getBoundingClientRect() : null;
          const bottom = dock ? Math.min(view.innerHeight, dock.bottom) : view.innerHeight;
          if (dock) later.style.setProperty("--ask-picker-limit", (bottom - 2 * gap) + "px");
          let height = later.offsetHeight;
          if (picking && this.sheet) later.parentElement.style.setProperty("--ask-picker-height", height + "px");
          const rect = more.getBoundingClientRect();
          if (dock && rect.bottom + height + 2 * gap > bottom) {
            later.dataset.shortRows = "";
            height = later.offsetHeight;
          }
          const width = later.offsetWidth;
          const placement = view.getComputedStyle(later).getPropertyValue("--ask-options-placement").trim();
          let left = rect.right - width, top = rect.top - height - gap;
          if (placement === "above-label") {
            top = responseLabel.getBoundingClientRect().top - height - gap;
          } else if (placement === "beside") {
            left = rect.right + gap;
            top = rect.bottom - height;
          } else if (placement === "below" && rect.bottom + gap + height <= bottom - gap) {
            top = rect.bottom + gap;
          } else if (dock) {
            // A short dock has space alongside the Inspector.
            left = dock.left - width - gap;
            top = rect.bottom - height;
          }
          later.style.left = Math.max(gap, Math.min(left, view.innerWidth - width - gap)) + "px";
          later.style.top = Math.max(gap, Math.min(top, bottom - height - gap)) + "px";
        };
        // Native toggle events can coalesce across a quick Escape and reopen.
        later.addEventListener("beforetoggle", event => {
          const open = event.newState === "open";
          more.setAttribute("aria-expanded", String(open));
          if (!open) {
            view.removeEventListener("resize", closeOptions);
            return;
          }
          record.updateDraft();
          view.addEventListener("resize", closeOptions, {once: true});
          view.requestAnimationFrame(record.positionOptions);
        });
        later.addEventListener("click", event => {
          if (event.target.closest("button") && !event.target.closest(".ask-snooze-toggle") && !event.target.disabled) later.hidePopover();
        }, {capture: true});
      }
      if (thread) {
        if (entry.children.length) {
          form.dataset.responses = decision ? "options" : "actions";
          form.append(entry);
        }
        if (!canResolve) {
          form.dataset.responses = "actions";
          hint.textContent = copy.reply.converseTitle;
        }
        if (form.dataset.responses === "options" && !legacy) hint.textContent = copy.optionHint;
        hint.id = "queue-answer-help-" + ask.id;
        input.setAttribute("aria-describedby", hint.id);
        input.title = hint.textContent;
        form.append(later);
        element.append(replied);
        this.attachResponse(record, ask, form, structured, hint);
        record.sync();
      } else {
        const footer = this.node("div", "", "ask-inspector-footer");
        footer.append(reply, entry, later, error);
        form.append(footer);
        element.append(form);
        record.sync();
      }

      record.snoozed = snoozedSection;
      record.readDraft = () => ({text: input.value, values: structured?.values, option: selectedOption});
      record.update = current => {
        const now = this.clock();
        const elapsed = formatAge(current.age_seconds);
        const ageText = elapsed === "just now" ? elapsed : elapsed + " ago";
        if (thread && age.dataset.elapsed !== elapsed) {
          age.dataset.elapsed = elapsed;
          age.replaceChildren(this.node("span", "asked", "sr-only"), this.node("span", ageText));
        } else if (!thread) age.textContent = "asked " + ageText;
        blocking.hidden = grouped || !current.blocking;
        stale.hidden = !current.stale;
        stale.textContent = !current.stale ? "" : current.stale_reason === "thread_closed"
          ? "Stale · thread closed" : current.stale_reason === "role_vacant"
          ? "Stale · role has no holder" : "Stale · thread idle " + formatAge(current.idle_seconds);
        // In the Queue the Overdue section already supplies the status for non-blocking rows.
        const deadline = current.due_at && formatDay(current.due_at, now);
        const showOverdue = current.overdue && (!grouped || current.blocking);
        due.hidden = thread ? !deadline && !showOverdue : !current.due_at;
        age.hidden = !Number.isFinite(current.age_seconds);
        const overduePrefix = !thread && this.sheet ? "Overdue since " : "Overdue · due ";
        due.textContent = deadline ? (showOverdue ? overduePrefix : "Due ") + deadline
          : showOverdue ? copy.groups.overdue : "";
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
      meta.append(this.node("span", copy.kinds[ask.kind] || (thread && copy.decisionKinds[ask.kind]) || ask.kind, "ask-kind"),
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
        this.reportError?.(error);
        for (const control of record.controls) control.disabled = false;
        record.error.textContent = (error?.message || String(error)).replace(/[.\s]*$/, ".") + (keepsInput ? " Your input is kept." : "");
        record.error.hidden = false;
        return null;
      } finally {
        this.pending.delete(ask.id);
        record.sync?.();
      }
    }
    submit(ask, record, path, body) { return this.attempt(ask, record, () => this.api(path, body)); }
  }

  class AsksView extends AskRows {
    constructor({document, api, openThread, navigate, close, copyText, reopenEnabled = false, clock = () => Date.now(),
                 compose, threadInfo, messageSent, storage, reportError, requestId = () => globalThis.crypto.randomUUID()}) {
      super();
      Object.assign(this, {document, api, openThread, navigate, close, copyText, clock,
        compose, threadInfo, messageSent, storage, requestId, reopenEnabled, reportError});
      // A backend that records replies says so in its configuration; until then this browser keeps the mark.
      this.replyRecords = false;
      this.ownerReplies = false;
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
      elements.summary.hidden = true;
      elements.close.before?.(elements.sections);
      elements.list.addEventListener("keydown", event => {
        if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || event.isComposing
            || event.target.closest("input, select, textarea, [contenteditable]")) return;
        const direction = event.key === "ArrowDown" ? 1 : event.key === "ArrowUp" ? -1 : 0;
        const row = event.target.closest(".ask-row");
        if (!row || this.section === "resolved") return;
        if (direction) {
          event.preventDefault();
          const target = this.order[this.order.indexOf(row.dataset.id) + direction];
          if (target) this.focusResponse(target);
        } else if (event.key === "ArrowRight" && event.target.matches(".ask-disclosure")) {
          event.preventDefault();
          this.focusResponse(row.dataset.id);
          const first = row.querySelector(".ask-fields :is(input, textarea, button, select), .ask-entry button");
          (first || row.querySelector(".ask-note")).focus();
        } else if (event.key === "ArrowLeft") {
          event.preventDefault();
          row.querySelector(".ask-response").open = false;
          row.querySelector(".ask-disclosure").focus();
        }
      });
      elements.sections.setAttribute("aria-label", copy.viewName + " sections");
      for (const section of SECTIONS) {
        const tab = this.button("", () => this.select(section), "asks-section");
        tab.setAttribute("role", "tab");
        tab.onkeydown = event => {
          if (event.key === "ArrowDown" && this.section !== "resolved" && this.order?.length) {
            event.preventDefault();
            this.focusResponse(this.order[0]);
          } else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
            event.preventDefault();
            const offset = event.key === "ArrowLeft" ? -1 : 1;
            const next = SECTIONS[(SECTIONS.indexOf(section) + offset + SECTIONS.length) % SECTIONS.length];
            this.tabs.get(next).tab.focus();
            this.select(next);
          }
        };
        tab.setAttribute("aria-controls", "asks-list");
        const count = this.node("span", "", "asks-section-count");
        tab.append(this.node("span", copy.sections[section]), count);
        this.tabs.set(section, {tab, count});
        elements.sections.append(tab);
      }
      elements.close.setAttribute("aria-label", "Close " + copy.viewName);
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
      this.elements.list.scrollTop = 0;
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
        const own = item => ownerOf(item) === threadId;
        items = items?.filter(own) ?? null;
        resolvedItems = resolvedItems?.filter(own) ?? null;
      }
      if (items) {
        ++this.sequence;
        if (threadId) {
          this.open = [...this.open.filter(item => ownerOf(item) !== threadId), ...items];
        } else {
          this.open = items.slice();
          this.loaded = true;
          this.forgetReplies();
        }
        this.failure = null;
      }
      if (resolvedItems) {
        if (threadId && this.resolvedLoaded) {
          this.resolved = [...resolvedItems, ...this.resolved.filter(item => ownerOf(item) !== threadId)];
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
        this.reportError?.(error);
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
    // One native disclosure owns each response. The question, thread and consequence
    // stay outside it, so switching decisions never removes context or a draft.
    attachResponse(record, ask, form, structured, hint) {
      const {element, input, error} = record;
      const response = this.node("details", "", "ask-response");
      response.name = "queue-response";
      const toggle = this.node("summary", "", "ask-disclosure");
      toggle.setAttribute("aria-label", copy.response + splitQuestion(ask.question).title);
      toggle.title = copy.navigation;
      response.append(toggle, form);
      element.append(response, error);
      Object.assign(record, {response, toggle});
      const draft = this.node("span", copy.draft, "ask-draft");
      draft.hidden = true;
      element.append(draft);
      record.updateDraft = () => {
        const changed = ask.fields?.some(field => structured.values[field.id] !== (field.default ?? null));
        draft.hidden = !input.value.trim() && !changed;
        record.updateSnoozeDraft?.();
      };
      if (structured) {
        for (const type of ["click", "input", "change"]) form.addEventListener(type, record.updateDraft);
      }
      element.addEventListener("click", event => {
        if (event.target.closest("a, button, details") || this.document.getSelection()?.toString()) return;
        toggle.click();
        toggle.focus({preventScroll: true});
      });
      response.addEventListener("toggle", () => {
        if (!response.open || !response.isConnected) return;
        if (form.dataset.responses === "options" && !this.legacy) input.placeholder = copy.custom;
        if (form.dataset.responses === "actions") {
          input.placeholder = copy.note;
          input.setAttribute("aria-label", copy.note + " " + ask.question);
        }
        this.revealResponse(element);
      });
    }
    revealResponse(element) {
      const list = this.elements.list;
      element.scrollIntoView({block: element.offsetHeight > list.clientHeight ? "start" : "nearest"});
    }
    focusResponse(id) {
      const record = this.records.get(id);
      if (!record) return;
      record.response.open = true;
      record.toggle.focus({preventScroll: true});
      this.revealResponse(record.element);
    }
    renderOpen() {
      const snoozedSection = this.section === "snoozed";
      const visible = this.open.filter(ask => this.isSnoozed(ask) === snoozedSection);
      const groups = snoozedSection
        ? (visible.length ? [{key: "snoozed", title: "", urgent: false,
            items: visible.slice().sort((a, b) => String(a.snoozed_until).localeCompare(String(b.snoozed_until)))}] : [])
        : openGroups(visible);
      // Retain inactive rows across tabs. Moving between Open and Snoozed
      // changes the available actions, but the same draft goes with the ask.
      const live = new Set(this.open.map(ask => String(ask.id)));
      for (const group of groups) for (const ask of group.items) {
        const key = String(ask.id);
        const previous = this.records.get(key);
        // A handoff changes the destination captured by the row’s conversation controls.
        const responseKey = JSON.stringify([ask.kind, ask.resolutions, ownerOf(ask)]);
        if (previous?.snoozed !== snoozedSection || previous.responseKey !== responseKey) {
          const record = this.buildRow(ask, {
            snoozed: snoozedSection, grouped: !snoozedSection, draft: previous?.readDraft(),
          });
          record.responseKey = responseKey;
          if (previous?.response.open) record.response.open = true;
          this.records.set(key, record);
        }
        this.records.get(key).update(ask);
      }
      for (const key of [...this.records.keys()]) if (!live.has(key)) this.records.delete(key);
      // Reuse rows across refreshes so a typed note, focus and selection survive.
      const signature = this.section + "|" + JSON.stringify(groups.map(group => [
        group.key, group.title, group.items.map(ask => [ask.id, this.records.get(String(ask.id)).responseKey]),
      ]));
      if (signature === this.signature) return;
      const sameSection = this.order?.length && this.signature?.startsWith(this.section + "|");
      this.signature = signature;
      const {list} = this.elements;
      const previous = list.querySelector?.(".ask-response[open]")?.closest(".ask-row").dataset.id;
      const index = previous ? this.order.indexOf(previous) : -1;
      this.order = groups.flatMap(group => group.items.map(ask => String(ask.id)));
      const advance = sameSection && index >= 0 && !this.order.includes(previous);
      if (!sameSection) list.scrollTop = 0;
      const active = this.document.activeElement;
      const selectionStart = active?.selectionStart, selectionEnd = active?.selectionEnd;
      list.replaceChildren();
      if (!groups.length) {
        const empty = this.node("p", copy.empty[this.section], "asks-empty");
        empty.setAttribute("role", "status");
        list.append(empty);
        if (advance) this.tabs.get(this.section).tab.focus();
        return;
      }
      const projectCount = visible.filter(ask => !ask.blocking && !ask.overdue).length;
      const hasPriority = !groups[0].key.startsWith("project:");
      let projects;
      for (const group of groups) {
        const byProject = group.key.startsWith("project:");
        if (byProject && !projects) {
          projects = this.node("section", "", "ask-projects");
          if (hasPriority) {
            const heading = this.node("h3", copy.other, "asks-other-title");
            heading.append(this.node("span", String(projectCount), "ask-group-count"));
            projects.append(heading);
          }
          list.append(projects);
        }
        const section = this.node("section", "", "ask-group" + (group.urgent ? " ask-group-urgent" : ""));
        if (group.title) {
          const heading = this.node(byProject && hasPriority ? "h4" : "h3",
            group.title, "ask-group-title" + (byProject ? " sr-only" : ""));
          heading.append(this.node("span", String(group.items.length), "ask-group-count"));
          section.append(heading);
        }
        for (const ask of group.items) section.append(this.records.get(String(ask.id)).element);
        (byProject ? projects : list).append(section);
      }
      if (advance) this.focusResponse(this.order[Math.min(index, this.order.length - 1)]);
      else if (!sameSection && !this.order.some(id => this.records.get(id).response.open)) {
        this.records.get(this.order[0]).response.open = true;
      }
      if (active && list.contains?.(active)) {
        active.focus?.();
        if (selectionStart != null) active.setSelectionRange?.(selectionStart, selectionEnd);
      }
    }
    renderResolved() {
      const {elements} = this;
      this.signature = null;
      this.order = [];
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
    reopenControls(ask, label = "Reopen") {
      if (!this.reopenEnabled || ask.resolution !== "dismissed") return [];
      const error = this.node("p", "", "ask-row-error");
      error.setAttribute("role", "alert");
      error.hidden = true;
      const button = this.button(label, () => this.reopen(ask, {controls: [button], error}), "quiet");
      button.setAttribute("aria-label", label + ": " + splitQuestion(ask.question).title);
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
      ++this.sequence;
      this.open = this.open.filter(item => item.id !== ask.id);
      if (!this.legacy) this.resolved = [{...ask, ...saved, stale: false, overdue: false, snoozed: false}, ...this.resolved];
      this.render();
    }
    async snooze(ask, until, record) {
      const saved = await this.submit(ask, record, "asks/" + encodeURIComponent(ask.id) + "/snooze", {until});
      if (!saved) return;
      ++this.sequence;
      this.open = this.open.map(item => item.id === ask.id
        ? {...item, snoozed_until: saved.snoozed_until, snoozed: saved.snoozed_until != null} : item);
      this.render();
    }
    /* Send the user's own words to the asking conversation as their message. The ask stays open and shows the reply. */
    async reply(ask, text, record) {
      const owner = ownerOf(ask);
      const sent = await this.attempt(ask, record, async () => {
        if (!owner) throw new Error(copy.reply.vacant);
        if (this.threadInfo?.(owner)?.browser_session === false) throw new Error(copy.reply.external);
        // The same text sent again after an unconfirmed attempt must not arrive twice.
        if (record.replyAttempt?.text !== text) record.replyAttempt = {text, id: this.requestId()};
        if (this.ownerReplies && ask.owner_session_id !== undefined) {
          // The backend sends the reply only if this conversation still owns the ask when it accepts it.
          try {
            return await this.api("asks/" + encodeURIComponent(ask.id) + "/reply",
              {text, requestId: record.replyAttempt.id, owner_session_id: owner});
          } catch (error) {
            if (error?.code === "ask_owner_changed") {
              record.replyAttempt = null;
              this.refresh?.({background: true}).catch(() => {});
            }
            throw error;
          }
        }
        await this.api("sessions/" + encodeURIComponent(owner) + "/messages",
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
      this.messageSent?.(owner);
      if (sent !== true) {
        // The backend recorded the reply with its delivery.
        this.open = this.open.map(item => item.id === ask.id
          ? {...item, reply_text: sent.reply_text, replied_at: sent.replied_at} : item);
        this.render();
        return;
      }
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
      const reference = copy.reply.reference(ask) + text, owner = ownerOf(ask);
      if (!owner) throw new Error(copy.reply.vacant);
      if (!this.compose) return this.openThread(owner);
      // The typed text moves to the conversation's draft only when that draft took it.
      if (await this.compose(owner, reference)) { record.input.value = ""; record.sync(); }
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

  /* A conversation uses the same records and actions as the Queue. The modal and nonmodal
     presentations share a dialog and one set of controls, including during a viewport change. */
  class ThreadAsksView extends AskRows {
    constructor({document, source, element, onError, mobileMedia, onLayout, view}) {
      super();
      Object.assign(this, {document, source, element, onError, onLayout});
      this.thread = null;
      this.records = new Map();
      this.shown = new Set();
      this.markers = new Map();
      if (!element) return;
      const $ = id => document.getElementById(id);
      this.toggle = $("thread-asks-toggle");
      this.badge = $("thread-asks-count");
      this.position = $("thread-asks-position");
      this.queue = $("thread-asks-queue");
      this.listToggle = this.button("", () => this.showList(!this.listOpen), "ask-list-toggle");
      this.listToggle.setAttribute("aria-controls", "thread-asks-queue");
      this.listToggle.setAttribute("aria-expanded", "false");
      this.content = $("thread-asks-content");
      this.previous = $("thread-asks-previous");
      this.next = $("thread-asks-next");
      this.closeButton = $("thread-asks-close");
      this.pending = source.pending;
      const narrow = view.matchMedia?.("(max-width: 880px)");
      const layout = () => this.setSheet(Boolean(narrow?.matches || mobileMedia?.matches));
      for (const media of [narrow, mobileMedia]) media?.addEventListener("change", layout);
      layout();
      this.toggle.onclick = () => this.element.open ? this.close() : this.open();
      this.closeButton.onclick = () => this.close();
      this.previous.onclick = () => this.step(-1);
      this.next.onclick = () => this.step(1);
      // WebKit can cancel the modal on Escape while its options popover is still open.
      element.addEventListener("keydown", event => {
        if (event.key !== "Escape") return;
        if (this.listOpen) {
          event.preventDefault();
          this.showList(false);
          this.listToggle.focus();
          return;
        }
        const options = element.querySelector("[popover]:popover-open");
        if (!options) return;
        event.preventDefault();
        event.stopPropagation();
        options.hidePopover();
        element.querySelector(".ask-options-toggle")?.focus({preventScroll: true});
      });
      element.addEventListener("cancel", event => { event.preventDefault(); this.close(); });
      element.addEventListener("click", event => {
        if (this.sheet && event.target === element && event.clientY < element.getBoundingClientRect().top) this.close();
      });
      document.addEventListener("keydown", event => {
        if (event.key !== "Escape" || event.defaultPrevented || !element.open || this.sheet
            || document.querySelector("dialog:modal, [popover]:popover-open")) return;
        event.preventDefault();
        this.close();
      });
      this.render();
    }
    get legacy() { return this.source.legacy; }
    get clock() { return this.source.clock; }
    get copyText() { return this.source.copyText; }
    get navigate() { return this.source.navigate; }
    get docked() { return !this.sheet && this.element?.open; }
    fail(error) { this.onError?.(error); }
    reply(ask, text, record) { return this.source.reply(ask, text, record); }
    converse(ask, text, record) { return this.source.converse(ask, text, record); }
    replyOf(ask) { return this.source.replyOf(ask); }

    async resolve(ask, body, record) {
      if (body.resolution === "dismissed") this.dismissed = ask.id;
      await this.source.resolve(ask, body, record);
      if (body.resolution !== "dismissed") this.advanceAfter(ask);
    }
    async snooze(ask, until, record) {
      await this.source.snooze(ask, until, record);
      if (until != null) this.advanceAfter(ask);
    }
    advanceAfter(ask) {
      if (this.thread !== ownerOf(ask) || this.selected !== ask.id) return;
      const item = this.items.find(item => item.id === ask.id);
      if (item?.status !== "resolved" && item && !this.isSnoozed(item)) return;
      const waiting = this.items.find(item => item.status !== "resolved" && !this.isSnoozed(item));
      if (waiting) this.select(waiting.id, this.closeButton);
    }

    setThread(thread) {
      thread = thread || null;
      if (thread === this.thread) return Promise.resolve();
      this.close({restoreFocus: false});
      this.thread = thread;
      this.selected = null;
      this.records.clear();
      this.shown.clear();
      this.dismissed = null;
      this.render();
      const {source} = this;
      const due = source.clock() - (source.resolvedReadAt ?? -Infinity) >= RESOLVED_REREAD_MILLISECONDS;
      return thread && this.element && due ? source.readResolved() : Promise.resolve();
    }
    showList(open) {
      this.listOpen = open;
      this.listToggle.setAttribute("aria-expanded", String(open));
      if (open) {
        this.element.dataset.listOpen = "";
        this.queueEntries.find(entry => Number(entry.dataset.ask) === this.selected)?.focus();
      } else delete this.element.dataset.listOpen;
    }
    setSheet(sheet) {
      if (this.sheet === sheet) return;
      const {element, document} = this, active = document.activeElement;
      const open = element.open;
      if (open) element.close();
      this.showList(false);
      this.sheet = sheet;
      if (sheet) element.dataset.sheet = "";
      else delete element.dataset.sheet;
      this.toggle.setAttribute("aria-haspopup", sheet ? "dialog" : "false");
      if (open) {
        this.show();
        this.render();
        const focus = element.contains(active) && active.getClientRects().length ? active : this.closeButton;
        focus.focus({preventScroll: true});
        if (this.docked) this.revealSelection();
        if (focus !== this.closeButton) focus.scrollIntoView?.({block: "nearest"});
        this.onLayout?.();
      }
    }
    show() {
      if (this.sheet) this.element.showModal();
      else this.element.show();
    }
    open(id, origin = this.toggle) {
      if (!this.items.length) return;
      if (!this.element.open) {
        this.origin = origin;
        this.show();
      }
      this.select(id ?? this.selected ?? this.items[0].id, this.closeButton);
      this.toggle.setAttribute("aria-expanded", "true");
      this.onLayout?.();
    }
    close({restoreFocus = true} = {}) {
      if (!this.element?.open) return;
      const wasInside = this.element.contains(this.document.activeElement);
      this.showList(false);
      this.element.close();
      this.toggle.setAttribute("aria-expanded", "false");
      this.render();
      this.onLayout?.();
      if (restoreFocus && wasInside) {
        const fallback = this.toggle.hidden ? this.timeline : this.toggle;
        (this.origin?.isConnected ? this.origin : fallback)?.focus({preventScroll: true});
      }
      this.origin = null;
    }
    select(id, focus) {
      if (this.listOpen) {
        this.showList(false);
        focus ??= this.listToggle;
      }
      const unchanged = id === this.selected;
      this.selected = id;
      this.render();
      if (unchanged && this.docked) this.revealSelection();
      focus?.focus({preventScroll: true});
    }
    step(offset) {
      const index = this.items.findIndex(ask => ask.id === this.selected);
      const ask = this.items[index + offset];
      if (!ask) return;
      this.select(ask.id, index + offset === 0 ? this.next :
        index + offset === this.items.length - 1 ? this.previous : null);
    }
    /* Blocking first, then overdue, then oldest first. Snoozed and resolved follow. */
    openAsks() {
      if (!this.thread) return [];
      const rank = ask => this.isSnoozed(ask) ? 3 : ask.blocking ? 0 : ask.overdue ? 1 : 2;
      return this.source.open.filter(ask => ownerOf(ask) === this.thread)
        .sort((a, b) => rank(a) - rank(b) || b.age_seconds - a.age_seconds || a.id - b.id);
    }
    setTimeline(timeline, thread, focus) {
      this.timeline = timeline;
      this.timelineThread = thread;
      this.renderMarkers();
      if (focus?.isConnected && [...this.markers.values()].includes(focus)) focus.focus({preventScroll: true});
    }
    renderMarkers() {
      if (this.timelineThread !== this.thread || !this.timeline) return;
      const asks = this.openItems || [];
      const live = new Set(asks.map(ask => ask.id));
      for (const [id, marker] of this.markers) {
        if (!live.has(id)) { marker.remove(); this.markers.delete(id); }
      }
      if (!asks.length) {
        this.markerGroup?.remove();
        return;
      }

      // Only recorded message footers bracket a request. Ignore times inside tools and Markdown.
      const messages = [...this.timeline.querySelectorAll(":scope > .message > .message-footer > time[datetime]")]
        .map(time => ({at: Date.parse(time.dateTime), message: time.parentElement.parentElement}))
        .filter(entry => Number.isFinite(entry.at))
        .sort((a, b) => a.at - b.at);
      const ordered = asks.map(ask => {
        const at = Date.parse(ask.created_at);
        return {ask, at: Number.isFinite(at) ? at : Infinity};
      }).sort((a, b) => a.at - b.at || a.ask.id - b.ask.id);

      const focus = this.document.activeElement;
      const fallback = [];
      let later = 0, previous;
      for (const {ask, at} of ordered) {
        const marker = this.updateMarker(ask);
        // Advance once across the transcript, including every message tied with this request.
        while (later < messages.length && messages[later].at <= at) previous = messages[later++].message;
        if (!previous || later === messages.length) {
          fallback.push(marker);
          continue;
        }
        if (previous.nextElementSibling !== marker) this.timeline.insertBefore(marker, previous.nextElementSibling);
        previous = marker;
      }
      if (fallback.length) {
        this.markerGroup ??= this.node("div", "", "ask-timeline-unplaced");
        let next = this.markerGroup.firstElementChild;
        for (const marker of fallback) {
          if (marker !== next) this.markerGroup.insertBefore(marker, next);
          next = marker.nextElementSibling;
        }
        if (this.timeline.lastElementChild !== this.markerGroup) this.timeline.append(this.markerGroup);
      } else {
        this.markerGroup?.remove();
      }
      if (focus?.isConnected && focus !== this.document.activeElement && [...this.markers.values()].includes(focus)) {
        focus.focus({preventScroll: true});
      }
    }
    updateMarker(ask) {
      let marker = this.markers.get(ask.id);
      if (!marker) {
        marker = this.button("", () => this.open(ask.id, marker), "ask-timeline-marker");
        marker.setAttribute("aria-controls", "thread-asks");
        marker.append(this.node("span", "", "ask-marker-title"), this.node("span", "", "ask-marker-status"),
          this.node("span", "", "ask-marker-action"));
        this.markers.set(ask.id, marker);
      }
      const snoozed = this.isSnoozed(ask);
      const blocking = ask.blocking && !snoozed;
      const expanded = this.element.open && this.selected === ask.id;
      const title = splitQuestion(ask.question).title;
      const status = snoozed ? copy.sections.snoozed : blocking ? copy.groups.blocking : ask.overdue ? "" : "Waiting";
      const detail = [status, ask.overdue && copy.groups.overdue].filter(Boolean).join(" · ");
      const [question, state, action] = marker.children;
      if (question.textContent !== title) question.textContent = title;
      if (state.textContent !== detail) state.textContent = detail;
      const label = expanded ? "Viewing" : "Open";
      if (action.textContent !== label) action.textContent = label;
      marker.setAttribute("aria-label", label + " ask: " + title + " · " + detail);
      marker.setAttribute("aria-expanded", String(expanded));
      marker.classList.toggle("ask-marker-blocking", blocking);
      marker.classList.toggle("ask-marker-overdue", ask.overdue && !snoozed);
      marker.classList.toggle("ask-marker-snoozed", snoozed);
      return marker;
    }
    render() {
      if (!this.element) return;
      const {source, document} = this;
      const open = this.openItems = this.openAsks();
      const logged = this.thread && !this.legacy ? source.resolved.filter(ask => ownerOf(ask) === this.thread) : [];
      const ids = new Set(open.map(ask => ask.id));
      const departed = [...this.shown].some(id => !ids.has(id) && !logged.some(ask => ask.id === id));
      this.shown = ids;
      if (departed) source.readResolved().catch(error => this.fail(error));
      this.items = [...open, ...logged.filter(ask => !ids.has(ask.id)).slice(0, THREAD_HISTORY_ROWS)];
      const waiting = open.filter(ask => !this.isSnoozed(ask));
      const blocking = waiting.filter(ask => ask.blocking).length;
      this.toggle.hidden = !this.items.length && !this.element.open;
      this.toggle.setAttribute("aria-description", waiting.length ? copy.entryTitle(waiting.length, blocking) : "");
      this.badge.hidden = !waiting.length;
      this.badge.textContent = waiting.length ? String(waiting.length) : "";
      this.badge.classList.toggle("asks-count-blocking", Boolean(blocking));
      this.renderMarkers();
      // Clearing stale records bounds retained input to the current conversation and live requests.
      const live = new Set(this.items.map(ask => this.recordKey(ask)));
      for (const key of this.records.keys()) if (!live.has(key)) this.records.delete(key);
      if (!this.element.open) return;
      const index = this.items.findIndex(ask => ask.id === this.selected);
      const selectedIndex = Math.max(index, 0);
      const ask = this.items[selectedIndex];
      this.selected = ask?.id;
      this.previous.disabled = selectedIndex === 0;
      this.next.disabled = selectedIndex >= this.items.length - 1;
      const position = this.sheet && this.items.length > 1
        ? copy.thread.position(selectedIndex, this.items.length, waiting.length) : copy.thread.open(waiting.length);
      if (this.sheet && this.items.length > 1) {
        if (this.listToggle.textContent !== position) {
          this.listToggle.textContent = position;
          this.listToggle.setAttribute("aria-label", "Asks, " + position);
        }
        if (this.position.children[0] !== this.listToggle) this.position.replaceChildren(this.listToggle);
      } else {
        if (this.listOpen) {
          this.showList(false);
          this.closeButton.focus();
        }
        if (this.position.textContent !== position) this.position.textContent = position;
      }
      this.renderQueue(logged.length);
      if (!ask) {
        this.content.replaceChildren(this.node("p", source.failure ? copy.thread.failed : copy.thread.empty, "ask-inspector-empty"));
        return;
      }
      const key = this.recordKey(ask);
      const previous = this.records.get(key);
      if (ask.status === "resolved") {
        if (!previous) {
          const row = this.buildResolvedRow(ask, {thread: false});
          row.append(...source.reopenControls(ask, this.dismissed === ask.id ? "Undo dismissal" : "Reopen"));
          this.records.set(key, {element: row});
        }
      } else {
        // Snooze changes the available actions. Carry the response over when this ask is next shown.
        const snoozed = this.isSnoozed(ask);
        if (previous?.snoozed !== snoozed) {
          this.records.set(key, this.buildRow(ask, {thread: false, snoozed, draft: previous?.readDraft()}));
        }
      }
      const record = this.records.get(key);
      record.updateLabel?.();
      record.update?.(ask);
      if (this.content.children[0] !== record.element) {
        const focused = this.content.contains(document.activeElement);
        this.content.replaceChildren(record.element);
        if (focused) this.closeButton.focus({preventScroll: true});
        if (this.docked) this.revealSelection();
      }
    }
    revealSelection() {
      const current = this.queueEntries.find(entry => Number(entry.dataset.ask) === this.selected);
      if (!current?.getBoundingClientRect) return;
      const viewport = this.queue.getBoundingClientRect();
      const top = current.getBoundingClientRect().top - viewport.top;
      const bottom = this.content.getBoundingClientRect().bottom - viewport.bottom;
      if (top < 0) this.queue.scrollTop += top;
      else if (bottom > 0) this.queue.scrollTop += Math.min(top, bottom);
    }
    recordKey(ask) {
      return ask.status === "resolved"
        ? [ask.id, ask.resolution, ask.resolved_at, this.source.reopenEnabled].join(":")
        : [ask.id, this.legacy].join(":");
    }
    renderQueue(loggedCount) {
      const signature = JSON.stringify([this.thread, loggedCount, this.items.map(ask => [ask.id, ask.question,
        ask.status, ask.blocking, ask.overdue, this.isSnoozed(ask)])]);
      if (signature !== this.queueSignature) {
        this.queueSignature = signature;
        const active = Number(this.document.activeElement?.dataset?.ask);
        const entries = this.items.map(ask => {
          const state = ask.status === "resolved" ? "resolved" : this.isSnoozed(ask) ? "snoozed" : ask.blocking ? "blocking" : "open";
          const title = splitQuestion(ask.question).title;
          const button = this.button("", () => this.select(ask.id), "ask-inspector-item");
          button.append(this.node("span", title));
          const urgency = state === "blocking" ? copy.groups.blocking
            : state === "open" && ask.overdue ? copy.groups.overdue : "";
          if (urgency) button.append(this.node("span", urgency, "ask-urgency"));
          button.addEventListener("keydown", event => {
            if ((!this.docked && !this.listOpen) || event.altKey || event.ctrlKey || event.metaKey) return;
            const index = this.queueEntries.indexOf(button);
            const target = {ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: this.queueEntries.length - 1}[event.key];
            if (Number.isInteger(target)) {
              event.preventDefault();
              this.queueEntries[target]?.focus();
            }
          });
          if (state !== "open") button.setAttribute("aria-label", title + ", " + state);
          button.dataset.ask = String(ask.id);
          button.dataset.state = state;
          return button;
        });
        this.queueEntries = entries;
        // Keep the editor connected during list updates, including IME composition.
        if (this.content.parentElement === this.queue) {
          for (const child of [...this.queue.children]) if (child !== this.content) child.remove();
          const split = entries.findIndex(entry => Number(entry.dataset.ask) === this.selected) + 1;
          this.content.before(...entries.slice(0, split));
          this.content.after(...entries.slice(split));
        } else this.queue.replaceChildren(...entries);
        if (loggedCount > THREAD_HISTORY_ROWS) {
          this.queue.append(this.node("p", copy.thread.noMore(loggedCount - THREAD_HISTORY_ROWS), "ask-inspector-empty"));
        }
        if (active) (entries.find(entry => Number(entry.dataset.ask) === active) ?? this.closeButton).focus({preventScroll: true});
      }
      for (const entry of this.queueEntries) {
        const current = Number(entry.dataset.ask) === this.selected;
        entry.setAttribute("aria-expanded", String(current));
        entry.setAttribute("aria-controls", "thread-asks-content");
        if (current) entry.setAttribute("aria-current", "true");
        else entry.removeAttribute("aria-current");
        if (current && this.docked && entry.nextElementSibling !== this.content) entry.after?.(this.content);
      }
      if ((!this.docked || !this.items.length) && this.content.parentElement === this.queue) this.queue.after(this.content);
    }
  }

  /* Workspace entry: the sidebar count, the dialog, the refresh cycle while it is open, the count
     on the navigation toggle, and the conversation Inspector. */
  class AsksUI {
    constructor({document, api, view = globalThis, navigate, onError, copyText, clock, kinds, replyRecords, ownerReplies, reopenEnabled,
                 openComposer, threadInfo, messageSent, storage, requestId, mobileMedia, onInspectorLayout, reportError}) {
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
        compose: (thread, text) => this.compose(thread, text), threadInfo, messageSent, storage, reopenEnabled, reportError,
        ...(requestId ? {requestId} : {}), ...(clock ? {clock} : {})});
      this.viewer.replyRecords = replyRecords === true;
      this.viewer.ownerReplies = ownerReplies === true;
      // The workspace already knows whether its backend predates kinds; opening the view asks again.
      if (kinds === false) this.viewer.setLegacy(true);
      this.thread = new ThreadAsksView({document, source: this.viewer, element: $("thread-asks"),
        view, mobileMedia, onLayout: onInspectorLayout, onError});
      const render = this.viewer.render.bind(this.viewer);
      // Every change to the list, including an in-place resolution, also updates both counts and the Inspector.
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
    /* Show the selected conversation’s asks and dismiss the previous conversation’s Inspector. */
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
        this.viewer.ownerReplies = config.askOwners === true;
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
      this.thread.close({restoreFocus: false});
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
