"use strict";
(() => {
  const localInput = (date, timezone) => {
    if (timezone) {
      const parts = Object.fromEntries(new Intl.DateTimeFormat("en-CA", {timeZone: timezone, year: "numeric", month: "2-digit",
        day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23"}).formatToParts(date).map(part => [part.type, part.value]));
      return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
    }
    return [date.getFullYear(), String(date.getMonth() + 1).padStart(2, "0"), String(date.getDate()).padStart(2, "0")].join("-") +
      "T" + [date.getHours(), date.getMinutes()].map(value => String(value).padStart(2, "0")).join(":");
  };
  function scheduledTime(value, now = Date.now(), timezone) {
    let date = new Date(value);
    if (timezone && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(value)) {
      const wall = Date.parse(value + "Z");
      let instant = wall;
      for (let attempt = 0; attempt < 4; attempt++) {
        const offset = Date.parse(localInput(new Date(instant), timezone) + "Z") - instant;
        instant = wall - offset;
      }
      date = new Date(instant);
    }
    if (!value || !Number.isFinite(date.getTime()) || date.getTime() <= now || localInput(date, timezone) !== value) {
      throw new Error("Choose a future date and time that exists in your local time zone.");
    }
    return date.getTime() / 1000;
  }
  const DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
  const DAY_ABBREVIATIONS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  function daysLabel(days) {
    const indexes = DAYS.map((day, index) => days.includes(day) ? index : -1).filter(index => index >= 0);
    // A run of three or more consecutive days reads as a range, e.g. Mon–Fri.
    const contiguous = indexes.length > 2 && indexes.every((day, position) => !position || day === indexes[position - 1] + 1);
    return contiguous ? `${DAY_ABBREVIATIONS[indexes[0]]}–${DAY_ABBREVIATIONS[indexes.at(-1)]}` :
      indexes.map(index => DAY_ABBREVIATIONS[index]).join(", ");
  }
  const DEFAULT_STARTING_DEADLINE_SECONDS = 12 * 3600;
  function durationLabel(seconds) {
    const [value, unit] = seconds % 3600 === 0 ? [seconds / 3600, "hour"] :
      seconds % 60 === 0 ? [seconds / 60, "minute"] : [seconds, "second"];
    return `${value} ${unit}${value === 1 ? "" : "s"}`;
  }
  function repeatLabel(recurrence) {
    if (!recurrence) return "";
    const base = recurrence.frequency === "interval" ? `Every ${recurrence.minutes} ${recurrence.minutes === 1 ? "minute" : "minutes"}` :
      {daily: "Daily", weekdays: "Weekdays", weekly: "Weekly", monthly: "Monthly"}[recurrence.frequency] || "";
    const parts = [base];
    if (recurrence.days_of_week) parts.push(daysLabel(recurrence.days_of_week));
    if (recurrence.active_hours) parts.push(`${recurrence.active_hours.start}–${recurrence.active_hours.end}`);
    return parts.filter(Boolean).join(" · ");
  }
  function previewRepeatLabel(rule, locale) {
    if (!rule?.active_hours) return repeatLabel(rule);
    // Active hours are wall times. Use a fixed UTC date on both sides of the
    // formatter so neither the device zone nor a DST transition shifts them.
    const clock = new Intl.DateTimeFormat(locale, {timeZone: "UTC", timeStyle: "short"});
    const wallTime = value => clock.format(new Date(`2000-01-01T${value}Z`));
    const {start, end} = rule.active_hours;
    return repeatLabel({...rule, active_hours: {start: wallTime(start), end: wallTime(end)}});
  }
  function upcomingPrompts(items, {threadId, matches = () => true} = {}) {
    return items.filter(item => ["scheduled", "waiting", "starting"].includes(item.state) &&
      (!threadId || item.target_thread_id === threadId) && matches(item))
      .sort((a, b) => a.run_at - b.run_at || a.id.localeCompare(b.id));
  }
  function promptViewport(prompt) {
    const style = getComputedStyle(prompt);
    return {
      width: prompt.clientWidth, height: prompt.clientHeight, scroll: prompt.scrollTop,
      font: style.font, lineHeight: parseFloat(style.lineHeight), padding: parseFloat(style.paddingTop),
      inset: parseFloat(style.paddingLeft) + parseFloat(style.paddingRight),
    };
  }

  function retainPromptSelection(prompt, previous, current) {
    const edge = prompt.selectionDirection === "backward" ? prompt.selectionStart : prompt.selectionEnd;
    // Textareas expose offsets but no line rectangles. Measure wrapping only
    // on resize, including the rest of the word at the active edge.
    const doc = prompt.ownerDocument;
    const mirror = doc.createElement("div");
    mirror.inert = true;
    Object.assign(mirror.style, {position: "fixed", visibility: "hidden", whiteSpace: "pre-wrap",
      overflowWrap: "break-word", pointerEvents: "none"});
    const text = prompt.value;
    const end = text.indexOf("\n", edge);
    mirror.textContent = text.slice(0, end < 0 ? text.length : end) + "\u200b";
    const range = doc.createRange();
    range.setStart(mirror.firstChild, edge);
    range.setEnd(mirror.firstChild, edge + 1);
    const lineTop = view => {
      mirror.style.width = (view.width - view.inset) + "px";
      mirror.style.font = view.font;
      mirror.style.lineHeight = view.lineHeight + "px";
      const rect = range.getBoundingClientRect();
      const center = rect.top + rect.height / 2 - mirror.getBoundingClientRect().top;
      return view.padding + Math.floor(center / view.lineHeight) * view.lineHeight;
    };
    doc.body.append(mirror);
    try {
      const oldTop = lineTop(previous) - previous.scroll;
      if (oldTop < -1 || oldTop + previous.lineHeight > previous.height + 1) return;
      const top = lineTop(current);
      const bottom = top + current.lineHeight;
      if (top < current.scroll) prompt.scrollTop = top - current.padding;
      else if (bottom > current.scroll + current.height) prompt.scrollTop = bottom + current.padding - current.height;
      current.scroll = prompt.scrollTop;
    } finally {
      mirror.remove();
    }
  }

  class ScheduledPromptsUI {
    constructor({document, api, getDraft, getThread, openThread, onSaved, onError, onChange, supportsRecurrence = true, supportsWindows = true}) {
      Object.assign(this, {document, api, getDraft, getThread, openThread, onSaved, onError, onChange, supportsRecurrence, supportsWindows});
      this.$ = id => document.getElementById(id);
      this.catalogs = new Map();
      this.items = [];
      this.threadItems = new Map();
      this.revision = 0;
      this.serverRevision = null;
      if (typeof ThreadMentions !== "undefined") {
        this.mentions = new ThreadMentions({input: this.$("schedule-message"), menu: this.$("schedule-mentions"), references: this.$("schedule-references"),
          getThread: () => this.requestId, canComplete: () => this.$("schedule-dialog").open && !this.saving,
          getWorkspace: () => this.$("schedule-workspace").value,
          loadFiles: async query => {const root=this.$("schedule-workspace").value.trim();return root.startsWith("/") ? (await this.api("files/search", {root,query})).entries : [];},
          loadThreads: async () => { const results = await Promise.all([this.api("threads"), this.api("threads?archived=true")]); return results.flatMap(r=>r.data); }});
        this.$("schedule-message").addEventListener("keydown", event => { if (!event.isComposing) this.mentions.keydown(event); });
      }
      this.$("schedule-prompt").onclick = () => this.open().catch(onError);
      this.$("scheduled-prompts").onclick = () => this.showList().catch(onError);
      this.$("new-schedule").onclick = () => this.open().catch(onError);
      this.$("schedule-model").onchange = () => {
        this.efforts();
        if (this.$("schedule-model").value) this.error("schedule-error", null);
      };
      this.trackEditorFocus();
      this.$("schedule-time").oninput = () => this.previewTime();
      this.$("schedule-repeat").onchange = () => this.repeatChanged();
      this.$("schedule-interval").oninput = () => this.previewTime();
      for (const id of [...DAYS.map(day => "schedule-day-" + day), "schedule-hours-start", "schedule-hours-end"]) {
        this.$(id).oninput = () => this.previewTime();
      }
      this.$("schedule-form").addEventListener("reset", () => queueMicrotask(() => this.repeatChanged()));
      this.$("schedule-form").onsubmit = event => { event.preventDefault(); return this.save(); };
      this.$("schedules-dialog").addEventListener("close", () => { clearInterval(this.timer); });
    }

    trackEditorFocus() {
      const body = this.$("schedule-form").querySelector?.(".schedule-form-body");
      if (!body) return;
      // A deliberate scroll takes precedence until keyboard navigation or a new focus.
      let manual = false, follow = true;
      const update = scrolling => {
        const field = this.document.activeElement;
        if (!body.contains(field)) return;
        const target = field.type === "checkbox" ? field.labels[0] : field;
        const bounds = body.getBoundingClientRect(), rect = target.getBoundingClientRect();
        const visible = rect.top >= bounds.top && rect.bottom <= bounds.bottom;
        if (scrolling) {
          follow = visible;
        } else if (follow && !visible && rect.height <= bounds.height) {
          target.scrollIntoView({block: "nearest", behavior: "instant"});
        }
      };
      const reveal = () => update(false);
      const resume = () => {
        manual = false;
        follow = true;
        requestAnimationFrame(reveal);
      };
      body.addEventListener("focusin", resume);
      body.addEventListener("keydown", event => { if (event.key === "Tab") resume(); });
      for (const type of ["wheel", "touchmove"]) {
        body.addEventListener(type, () => { manual = true; }, {passive: true});
      }
      body.addEventListener("scroll", () => { if (manual) update(true); });
      const prompt = this.$("schedule-message");
      let previous;
      prompt.addEventListener("focus", () => { previous = promptViewport(prompt); });
      prompt.addEventListener("scroll", () => {
        // Reflow can scroll the text before ResizeObserver runs.
        if (previous?.width === prompt.clientWidth && previous.height === prompt.clientHeight) {
          previous.scroll = prompt.scrollTop;
        }
      });
      const observer = new ResizeObserver(entries => {
        if (this.document.activeElement === prompt && entries.some(entry => entry.target === prompt)) {
          const current = promptViewport(prompt);
          if (previous && this.targetThread && !this.$("schedule-hours").hidden) {
            retainPromptSelection(prompt, previous, current);
          }
          previous = current;
        }
        reveal();
      });
      // Keep Tab order and reading order aligned with the columns. Move the
      // original controls so model options and permission choices survive rotation.
      const execution = this.$("schedule-execution");
      const compact = matchMedia("(max-width: 799px)");
      const placeSettings = () => {
        const column = compact.matches ? body.lastElementChild : body.firstElementChild;
        if (execution.parentNode === column) return;
        const focused = this.document.activeElement;
        if (column.moveBefore) column.moveBefore(execution, null);
        else {
          column.append(execution);
          if (execution.contains(focused)) focused.focus({preventScroll: true});
        }
        requestAnimationFrame(reveal);
      };
      compact.addEventListener("change", placeSettings);
      placeSettings();
      observer.observe(prompt);
      observer.observe(body);
      for (const column of body.children) observer.observe(column);
    }

    node(tag, text, className) {
      const node = this.document.createElement(tag);
      if (text != null) node.textContent = text;
      if (className) node.className = className;
      return node;
    }

    error(id, error) {
      const message = this.$(id);
      if (id === "schedule-error" && error && this.previewError === error.message) {
        // The alert supplies the actionable error on submit.
        const preview = this.$("schedule-preview");
        preview.setAttribute("aria-live", "off");
        preview.textContent = "Invalid schedule";
      }
      message.hidden = !error;
      message.textContent = error?.message || "";
      if (error && id === "schedule-error") message.scrollIntoView?.({block: "nearest"});
    }

    async open(item = null) {
      const draft = item ? {settings: item.settings, message: item.message, mentions: item.mentions} : this.getDraft();
      if (draft.images?.length) throw new Error("Scheduled prompts currently support text. Remove the attachments before scheduling.");
      if (this.saving || this.opening) return;
      this.opening = true;
      try {
        this.editing = item;
        this.requestId = item?.id || crypto.randomUUID();
        this.draft = draft;
        this.targetThread = item ? item.target_thread_id || null : draft.source || null;
        this.$("schedules-dialog").close();
        this.$("schedule-title").textContent = item ? "Edit scheduled prompt" : "Schedule prompt";
        this.error("schedule-error", null);
        this.$("schedule-message").value = draft.message || "";
        this.mentions?.restore(this.requestId, draft.message || "", draft.mentions || []);
        this.$("schedule-workspace").value = draft.settings.cwd || "";
        this.$("schedule-full-access").checked = !!draft.settings.yolo;
        const title = this.targetThread && this.getThread?.(this.targetThread)?.title;
        this.$("schedule-destination").textContent = this.targetThread ?
          "To existing thread · " + (title?.trim() ? title : this.targetThread) : "Start a new thread";
        this.$("schedule-delivery").textContent = this.targetThread ?
          "Uses the thread’s settings at delivery. Waits for the current turn and queued messages." :
          "Include everything the agent needs to work independently.";
        for (const id of ["schedule-workspace-field", "schedule-settings", "schedule-permissions"]) this.$(id).hidden = !!this.targetThread;
        for (const id of ["schedule-workspace", "schedule-model", "schedule-effort", "schedule-full-access"]) this.$(id).disabled = !!this.targetThread;
        const tomorrow = new Date(); tomorrow.setDate(tomorrow.getDate() + 1); tomorrow.setHours(0, 0, 0, 0);
        this.timezone = item?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone;
        this.$("schedule-time").value = localInput(item && item.run_at * 1000 > Date.now() ? new Date(item.run_at * 1000) : tomorrow, this.timezone);
        this.$("schedule-timezone").textContent = this.timezone;
        this.$("schedule-repeat").value = item?.recurrence?.frequency || "none";
        this.$("schedule-repeat").disabled = !this.supportsRecurrence;
        this.$("schedule-interval").value = item?.recurrence?.minutes || 60;
        const days = item?.recurrence?.days_of_week || DAYS;
        for (const day of DAYS) this.$("schedule-day-" + day).checked = days.includes(day);
        this.$("schedule-hours-start").value = item?.recurrence?.active_hours?.start || "";
        this.$("schedule-hours-end").value = item?.recurrence?.active_hours?.end || "";
        this.repeatChanged();
        this.$("schedule-save").disabled = true;
        this.$("schedule-model").replaceChildren();
        this.$("schedule-effort").replaceChildren();
        this.$("schedule-dialog").showModal();
        if (this.targetThread) return;
        const loading = this.node("option", "Loading models…");
        loading.value = "";
        this.$("schedule-model").append(loading);
        const results = await Promise.allSettled(["codex", "claude", "antigravity", "kimi", "muse"].map(async client => {
          const models = (await this.api("models?client=" + client)).data;
          this.catalogs.set(client, models);
        }));
        for (const [index, client] of ["codex", "claude", "antigravity", "kimi", "muse"].entries()) {
          if (results[index].status === "rejected") this.catalogs.delete(client);
        }
        const picker = this.$("schedule-model");
        picker.replaceChildren();
        for (const [client, models] of this.catalogs) {
          const group = this.node("optgroup"); group.label = client === "muse" ? "Muse Code" : client === "kimi" ? "Kimi Code" : client === "antigravity" ? "Google Antigravity" : client === "codex" ? "Codex" : "Claude Code";
          for (const model of models) {
            const option = this.node("option", model.displayName || model.model);
            option.value = JSON.stringify([client, model.model]); group.append(option);
          }
          picker.append(group);
        }
        const desired = JSON.stringify([draft.settings.client || "codex", draft.settings.model]);
        const options = [...picker.options];
        const preferred = this.catalogs.get(draft.settings.client || "codex") || [];
        const fallback = preferred.find(model => model.isDefault) || preferred[0];
        picker.value = options.some(option => option.value === desired) ? desired :
          fallback ? JSON.stringify([draft.settings.client || "codex", fallback.model]) : options[0]?.value || "";
        this.efforts(draft.settings.effort);
        if (draft.settings.model && !options.some(option => option.value === desired)) {
          this.error("schedule-error", new Error("The saved model is unavailable. Choose an available model before saving."));
          picker.value = ""; this.efforts();
        } else if (!options.length) {
          this.error("schedule-error", new Error("No models are available. Check your provider connection and reopen this form."));
        }
      } finally {
        this.opening = false;
        this.$("schedule-save").disabled = !this.targetThread && !this.$("schedule-model").value;
      }
    }

    efforts(preferred) {
      const [client, model] = JSON.parse(this.$("schedule-model").value || "[]");
      const selected = this.catalogs.get(client)?.find(item => item.model === model);
      const picker = this.$("schedule-effort"); picker.replaceChildren();
      for (const effort of selected?.supportedReasoningEfforts || []) {
        const option = this.node("option", effort.reasoningEffort); option.value = effort.reasoningEffort; picker.append(option);
      }
      if (!picker.options.length) { const option = this.node("option", "Model default"); option.value = ""; picker.append(option); }
      picker.value = [...picker.options].some(option => option.value === preferred) ? preferred : selected?.defaultReasoningEffort || picker.options[0].value;
      this.$("schedule-save").disabled = !selected || this.saving;
    }

    recurrence() {
      const frequency = this.$("schedule-repeat").value;
      if (frequency === "none") return null;
      if (!this.supportsRecurrence) throw new Error("Recurring jobs will be available after the runtime update completes.");
      const result = {frequency};
      if (frequency === "interval") {
        const minutes = Number(this.$("schedule-interval").value);
        if (!Number.isInteger(minutes) || minutes < 1 || minutes > 525600) throw new Error("Choose a repeat interval from 1 to 525600 whole minutes.");
        result.minutes = minutes;
      }
      if (!this.supportsWindows || !["interval", "daily"].includes(frequency)) return result;
      const days = DAYS.filter(day => this.$("schedule-day-" + day).checked);
      if (!days.length) throw new Error("Choose at least one day.");
      if (days.length < DAYS.length) result.days_of_week = days;
      if (frequency === "interval") {
        const start = this.$("schedule-hours-start").value, end = this.$("schedule-hours-end").value;
        if (Boolean(start) !== Boolean(end)) throw new Error("Choose both active-hours times, or clear both to run all day.");
        if (start && start === end) throw new Error("Choose different active-hours start and end times, or clear both to run all day.");
        if (start) result.active_hours = {start, end};
      }
      return result;
    }

    repeatChanged() {
      const interval = this.$("schedule-repeat").value === "interval";
      this.$("schedule-repeat-settings").className = interval ? "schedule-settings" : "";
      this.$("schedule-interval-field").hidden = !interval;
      this.$("schedule-interval").disabled = !interval;
      this.$("schedule-interval").required = interval;
      const windowed = this.supportsWindows && ["interval", "daily"].includes(this.$("schedule-repeat").value);
      this.$("schedule-days").hidden = !windowed;
      this.$("schedule-hours").hidden = !(windowed && interval);
      for (const id of ["schedule-hours-start", "schedule-hours-end"]) this.$(id).disabled = !(windowed && interval);
      const once = this.$("schedule-repeat").value === "none";
      // The window capability also identifies a backend with starting deadlines.
      const late = durationLabel(this.editing?.starting_deadline_seconds ?? DEFAULT_STARTING_DEADLINE_SECONDS);
      const note = [];
      if (!this.supportsWindows) {
        note.push("Keep your Mac awake and Ribbon Field running.",
          once ? "Missed prompts wait for you to choose Run now." : "Missed runs are skipped.");
      } else if (once) {
        note.push(`This prompt can start up to ${late} late.`, "After that, choose Run now to start it.");
      } else {
        note.push(`One run can start up to ${late} late.`);
        if (interval) note.push("It must start within its days and hours.");
        else if (windowed) note.push("It must start on a selected day.");
        note.push("Other missed runs are skipped.");
      }
      if (!once) note.push("Runs wait for the previous run to end.");
      if (this.supportsWindows) note.push("Ribbon Field must be running.");
      if (!this.supportsRecurrence) note.push("Recurring jobs will be available after the runtime update completes.");
      this.$("schedule-availability").textContent = note.join("\n");
      this.previewTime();
    }

    describeHours() {
      const start = this.$("schedule-hours-start"), end = this.$("schedule-hours-end");
      const guidance = this.$("schedule-hours-guidance");
      const active = !this.$("schedule-hours").hidden;
      const equal = active && !!start.value && start.value === end.value;
      const missingStart = active && !start.value && !!end.value;
      const missingEnd = active && !!start.value && !end.value;
      const text = equal ? "Choose different times, or clear both to run all day." :
        missingStart ? "Enter a start time, or clear the end time to run all day." :
        missingEnd ? "Enter an end time, or clear the start time to run all day." : "";
      guidance.hidden = !text;
      if (guidance.textContent !== text) guidance.textContent = text;
      for (const [field, missing] of [[start, missingStart], [end, missingEnd]]) {
        if (equal || missing) {
          field.setAttribute("aria-invalid", "true");
          field.setAttribute("aria-describedby", "schedule-hours-guidance");
        } else {
          field.removeAttribute("aria-invalid");
          field.removeAttribute("aria-describedby");
        }
      }
    }

    previewTime(locale) {
      this.describeHours();
      this.$("schedule-preview").setAttribute("aria-live", "polite");
      if (this.targetThread || this.$("schedule-model").value) this.error("schedule-error", null);
      try {
        this.previewError = null;
        const date = new Date(scheduledTime(this.$("schedule-time").value, Date.now(), this.timezone) * 1000);
        const rule = this.recurrence();
        const repeat = previewRepeatLabel(rule, locale);
        const hours = rule?.active_hours;
        const overnight = hours && hours.start > hours.end ? " overnight" : "";
        const detail = this.$("schedule-repeat").value === "monthly" ? " · Last day in shorter months" : "";
        const first = date.toLocaleString(locale, {timeZone: this.timezone, dateStyle: "medium", timeStyle: "short"});
        this.$("schedule-preview").textContent = (repeat ? "First run" : "Once") + " · " + first + " · " + this.timezone +
          (repeat ? "\n" + repeat + overnight + detail : "");
      } catch (error) {
        this.previewError = error.message;
        const preview = this.$("schedule-preview");
        const message = "Invalid schedule. " + error.message;
        if (preview.textContent !== message) preview.textContent = message;
      }
    }

    async save() {
      if (this.saving || this.opening) return;
      this.describeHours();
      this.saving = true; this.$("schedule-save").disabled = true; this.error("schedule-error", null);
      try {
        const [client, model] = JSON.parse(this.$("schedule-model").value || "[]");
        if (!this.targetThread && !model) throw new Error("Choose a model.");
        const settings = {cwd: this.$("schedule-workspace").value, client, model,
          effort: this.$("schedule-effort").value || null, yolo: this.$("schedule-full-access").checked};
        for (const key of ["repository_id", "project_id"]) {
          if (Object.hasOwn(this.draft.settings, key)) settings[key] = this.draft.settings[key];
        }
        const body = {message: this.$("schedule-message").value, run_at: scheduledTime(this.$("schedule-time").value, Date.now(), this.timezone), timezone: this.timezone,
          ...(this.targetThread ? {target_thread_id: this.targetThread} : {settings})};
        const recurrence = this.recurrence();
        if (recurrence || this.editing?.recurrence) body.recurrence = recurrence;
        const mentions = this.mentions?.snapshot() || [];
        if (mentions.length) body.mentions = mentions;
        const item = this.editing ? await this.api("schedules/" + encodeURIComponent(this.editing.id), {...body, action: "edit", version: this.editing.version}) :
          await this.api("schedules", {...body, id: this.requestId});
        this.accept(item);
        this.$("schedule-dialog").close();
        this.onSaved?.(this.draft);
        await this.showList();
      } catch (error) { this.error(this.$("schedule-dialog").open ? "schedule-error" : "schedules-error", error); }
      finally { this.saving = false; this.$("schedule-save").disabled = false; }
    }

    async showList(threadId = null) {
      this.listThreadId = threadId;
      this.$("schedules-description").textContent = threadId ? "Upcoming prompts for this thread." :
        "Manage upcoming runs and recurring jobs. Open a result thread to review the outcome.";
      this.error("schedules-error", null);
      this.renderList();
      if (!this.$("schedules-dialog").open) this.$("schedules-dialog").showModal();
      await this.refresh();
      clearInterval(this.timer);
      this.timer = setInterval(() => {
        if (this.$("schedules-dialog").open && !this.mutating && !globalThis.agentCoordEventsConnected) {
          this.refresh({background: true}).catch(error => this.error("schedules-error", error));
        }
      }, 5000);
    }

    hydrate(items, serverRevision = null) {
      if (!Array.isArray(items)) return;
      ++this.revision;
      if (typeof serverRevision === "string" && serverRevision) this.serverRevision = serverRevision;
      this.threadItems.clear();
      this.update(items);
      this.lastReadAt = Date.now();
    }

    hydrateThread(threadId, items) {
      if (!threadId || !Array.isArray(items)) return;
      this.threadItems.set(threadId, items);
    }

    async refresh({background = false} = {}) {
      if (background && globalThis.agentCoordEventsConnected && this.lastReadAt !== undefined) return;
      if (background && this.pending?.revision === this.revision) return this.pending.promise;
      // Conversation refreshes share one workspace-wide schedule list. The open
      // schedule manager polls for status changes on its own shorter interval.
      if (background && !this.$("schedules-dialog").open && this.lastReadAt !== undefined
          && Date.now() - this.lastReadAt < 15000) return;
      const request = {revision: ++this.revision};
      this.pending = request;
      request.promise = (async () => {
        const response = await this.api("schedules", undefined, {priority: background ? "low" : "auto"});
        const items = response.data;
        if (request.revision !== this.revision) return;
        if (typeof response.revision === "string" && response.revision) this.serverRevision = response.revision;
        this.threadItems.clear();
        this.update(items);
        this.lastReadAt = Date.now();
      })();
      try { await request.promise; }
      finally { if (this.pending === request) this.pending = null; }
    }

    update(items) {
      const changed = JSON.stringify(items) !== JSON.stringify(this.items);
      this.items = items;
      if (this.$("schedules-dialog").open) this.renderList();
      if (changed) this.onChange?.();
    }

    accept(item) {
      // Publish the mutation immediately; an older in-flight read cannot undo it.
      ++this.revision;
      this.serverRevision = null;
      if (item?.target_thread_id) this.threadItems.delete(item.target_thread_id);
      this.update([item, ...this.items.filter(previous => previous.id !== item.id)]);
    }

    upcoming(options) {
      if (options?.threadId && this.lastReadAt === undefined && this.threadItems.has(options.threadId)) {
        return upcomingPrompts(this.threadItems.get(options.threadId), options);
      }
      return upcomingPrompts(this.items, options);
    }

    renderThread(area, threadId) {
      if (!area) return;
      const items = threadId ? this.upcoming({threadId}) : [];
      const signature = JSON.stringify([threadId, items]);
      if (area.dataset.signature === signature) return;
      area.dataset.signature = signature;
      area.hidden = !items.length;
      area.onclick = items.length ? () => this.showList(threadId).catch(this.onError) : null;
      const label = `${items.length} scheduled ${items.length === 1 ? "prompt" : "prompts"}`;
      area.setAttribute("aria-label", label);
      area.title = items.length ? `${label} · ${new Date(items[0].run_at * 1000).toLocaleString(undefined,
        {timeZone: items[0].timezone, dateStyle: "medium", timeStyle: "short"})} · ${items[0].timezone}` : "";
    }

    renderUpcoming(area, items) {
      if (!items.length) return;
      const section = this.node("section", null, "thread-group upcoming-schedules");
      section.setAttribute("aria-label", "Scheduled prompts");
      section.append(this.node("h2", "Scheduled prompts"));
      const cards = this.node("div", null, "thread-cards");
      for (const item of items) cards.append(this.card(item));
      section.append(cards); area.append(section);
    }

    renderList() {
      const list = this.$("schedule-list"); list.replaceChildren();
      const items = this.listThreadId ? this.upcoming({threadId: this.listThreadId}) : this.items;
      if (!items.length) list.append(this.node("p", this.listThreadId ? "No upcoming prompts for this thread." : "No scheduled prompts yet.", "muted"));
      for (const item of items) list.append(this.card(item));
    }

    card(item) {
      const labels = {scheduled: "Scheduled", waiting: "Waiting for thread", starting: "Starting", running: "Running", completed: "Completed", failed: "Failed", missed: "Missed", cancelled: "Cancelled", paused: "Paused", review: "Needs review"};
      const card = this.node("article", null, "schedule-card");
      const title = this.node("h3", item.message);
      const time = new Date(item.run_at * 1000).toLocaleString(undefined, {timeZone: item.timezone, dateStyle: "medium", timeStyle: "short"});
      const repeat = repeatLabel(item.recurrence);
      const status = ["starting", "running"].includes(item.state) && ["paused", "cancelled"].includes(item.recurrence_status) ?
        `${labels[item.state]} · ${item.recurrence_status === "paused" ? "Pauses after this run" : "No further runs"}` : labels[item.state] || item.state;
      card.append(title, this.node("p", `${status}${repeat ? " · " + repeat : ""} · ${time} · ${item.timezone}`, "schedule-meta"));
      card.append(
        this.node("p", item.target_thread_id ? "Existing thread · " + (this.getThread?.(item.target_thread_id)?.title || "Uses its settings at delivery") : `New thread · ${item.settings.model} · ${item.settings.effort || "Model default"} · ${item.settings.yolo ? "Full access" : "Workspace access"}`, "muted"),
        this.node("p", item.cwd, "muted"));
      if (item.state === "waiting" && item.waiting_reason) card.append(this.node("p", item.waiting_reason, "muted"));
      if (item.error) card.append(this.node("p", item.error, "schedule-error"));
      if (item.last_run) {
        const last = item.last_run;
        const finished = new Date(last.run_at * 1000).toLocaleString(undefined, {timeZone: item.timezone, dateStyle: "medium", timeStyle: "short"});
        card.append(this.node("p", `Last run: ${labels[last.state] || last.state} · ${finished}`, "muted"));
        if (last.error && last.error !== item.error) card.append(this.node("p", last.error, "schedule-error"));
      }
      const actions = this.node("div", null, "dialog-actions");
      const button = (label, fn, mutates = true) => {
        const node = this.node("button", label, "quiet"); node.type = "button";
        node.onclick = async () => {
          if (this.mutating) return;
          if (mutates) this.mutating = true;
          node.disabled = true;
          try { await fn(); } catch (error) { this.onError(error); }
          finally { if (mutates) this.mutating = false; node.disabled = false; }
        }; actions.append(node);
      };
      if (["scheduled", "missed", "waiting", "paused"].includes(item.state)) {
        button("Edit", () => this.open(item), false);
      }
      if (item.recurrence && item.recurrence_status === "active") {
        button("Pause", async () => { this.accept(await this.api("schedules/" + item.id, {action: "pause", version: item.version})); await this.refresh(); });
      }
      if (item.recurrence_status === "paused" && item.state !== "review") {
        button("Resume", async () => { this.accept(await this.api("schedules/" + item.id, {action: "resume", version: item.version})); await this.refresh(); });
      }
      if (["scheduled", "missed", "waiting", "paused"].includes(item.state) || (item.recurrence && item.recurrence_status !== "cancelled")) {
        button("Cancel", async () => { this.accept(await this.api("schedules/" + item.id, {action: "cancel", version: item.version})); await this.refresh(); });
      }
      if (item.state === "missed") button("Run now", async () => {
        this.accept(await this.api("schedules/" + item.id, {action: "run_now", version: item.version})); await this.refresh();
      });
      const threadId = item.thread_id || item.last_run?.thread_id;
      if (threadId) button("Open thread", async () => { await this.openThread(threadId); this.$("schedules-dialog").close(); }, false);
      card.append(actions); return card;
    }
  }
  globalThis.ScheduledPromptsUI = ScheduledPromptsUI;
  if (typeof module !== "undefined") module.exports = {ScheduledPromptsUI, localInput, scheduledTime, upcomingPrompts, repeatLabel, daysLabel, durationLabel};
})();
