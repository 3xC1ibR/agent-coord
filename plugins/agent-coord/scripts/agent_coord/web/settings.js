/* Shared by workspace windows and the browser/native Settings surface. */
(() => {
  "use strict";
  const key = "agent-coord.new-session-defaults";
  const providers = {codex: "Codex", claude: "Claude Code", antigravity: "Google Antigravity", kimi: "Kimi Code", muse: "Muse Code"};
  const toggleClass = (node, name, active) => {
    if (!node?.classList) return;
    if (active) node.classList.add(name);
    else node.classList.remove(name);
  };
  const setHidden = (node, value) => { if (node) node.hidden = !!value; };
  function normalize(value) {
    if (!value || !Object.hasOwn(providers, value.client)) return {client: "codex", model: null, effort: null, yolo: false};
    const text = value => typeof value === "string" && value.trim() ? value.trim() : null;
    return {client: value.client, model: text(value.model), effort: text(value.effort), yolo: value.yolo === true};
  }
  function read(storage) {
    try { return normalize(JSON.parse((storage || globalThis.localStorage).getItem(key))); }
    catch { return normalize(null); }
  }
  function write(value, storage = globalThis.localStorage) {
    const saved = normalize(value);
    storage.setItem(key, JSON.stringify(saved));
    return saved;
  }
  function mount({document, api, config, report, clearError, errorSnapshot, onState}) {
    const $ = id => document.getElementById(id);
    const model = $("new-session-model"), effort = $("new-session-effort"), permissions = $("new-session-permissions");
    const status = $("new-session-defaults-status"), statusRow = status?.closest?.(".settings-row-status");
    const modelNote = $("new-session-model-note"), effortNote = $("new-session-effort-note");
    const permissionsDescription = $("new-session-permissions-description");
    const catalogs = new Map(), failures = new Map();
    let preference = read(), revision = 0, reasoningUnavailable = false, loadedOnce = false;
    let refreshing = false, savedNotice = false, refreshedNotice = false;
    let currentEffortItem = null, currentEffortLevels = [];
    let missingSavedEffort = false, effortUnsupported = false;
    const option = (label, value) => { const item = document.createElement("option"); item.textContent = label; item.value = value; return item; };
    const modelValue = (client, model) => JSON.stringify([client, model || ""]);
    const formatList = names => names.length <= 1 ? (names[0] || "") : names.length === 2 ? names[0] + " and " + names[1]
      : names.slice(0, -1).join(", ") + ", and " + names[names.length - 1];
    const setDescribedBy = (node, id) => {
      if (!node) return;
      if (id) node.setAttribute?.("aria-describedby", id);
      else node.removeAttribute?.("aria-describedby");
    };
    const keptChoicesPhrase = () => preference.model && preference.effort
      ? "Keeping saved model and reasoning level."
      : preference.model ? "Keeping saved model."
      : preference.effort ? "Keeping saved reasoning level."
      : "Using configured defaults.";
    function updatePermissionDescription() {
      if (!permissionsDescription) return;
      const full = preference.yolo;
      permissionsDescription.textContent = full
        ? "Full access active: new drafts run without approval prompts or sandbox restrictions."
        : "Uses the provider’s normal approval rules. Full access runs without approval prompts or sandbox restrictions.";
      toggleClass(permissionsDescription, "is-danger", full);
    }
    function syncEffortNote() {
      const catalogReady = catalogs.has(preference.client) && !failures.has(preference.client);
      const missingEffort = Boolean(preference.effort && !currentEffortLevels.some(level => level.reasoningEffort === preference.effort));
      missingSavedEffort = Boolean(catalogReady && currentEffortItem && missingEffort);
      effortUnsupported = Boolean(missingSavedEffort && !currentEffortLevels.length);
      if (effortNote) {
        effortNote.textContent = missingSavedEffort
          ? (effortUnsupported ? "Saved · not supported by this model" : "Saved · not listed for this model")
          : "";
        setHidden(effortNote, !missingSavedEffort);
      }
    }
    function syncFieldDescriptions() {
      const selectedFailed = failures.has(preference.client);
      const modelNoteVisible = Boolean(modelNote && !modelNote.hidden && modelNote.textContent);
      const effortNoteVisible = Boolean(effortNote && !effortNote.hidden && effortNote.textContent);
      setDescribedBy(model, modelNoteVisible ? "new-session-model-note" : selectedFailed ? "new-session-defaults-status" : "");
      setDescribedBy(effort, effortNoteVisible ? "new-session-effort-note" : (selectedFailed || reasoningUnavailable) ? "new-session-defaults-status" : "");
    }
    function syncStatus(overrideText) {
      const selectedFailed = failures.has(preference.client);
      const selectedHasCache = catalogs.has(preference.client);
      const savedModelMissing = Boolean(preference.model && !(catalogs.get(preference.client) || []).some(item => item.model === preference.model));
      const missingInLoadedCatalog = !selectedFailed && loadedOnce && savedModelMissing;
      const failedClients = [...failures.keys()];
      const cachedFailed = failedClients.filter(client => catalogs.has(client)).map(client => providers[client] || client);
      const uncachedFailed = failedClients.filter(client => !catalogs.has(client)).map(client => providers[client] || client);
      const hasWarning = !overrideText && !refreshing && (reasoningUnavailable || failures.size > 0 || missingInLoadedCatalog || missingSavedEffort);
      const prefix = savedNotice ? "Saved on this device. " : "";
      if (overrideText) {
        status.textContent = overrideText;
      } else if (refreshing) {
        status.textContent = loadedOnce ? "Refreshing models…" : "Loading models…";
      } else if (failures.size) {
        let detail = "";
        if (cachedFailed.length && uncachedFailed.length) {
          detail = selectedFailed && !selectedHasCache
            ? formatList(uncachedFailed) + " models could not load. " + keptChoicesPhrase()
              + " Could not refresh " + formatList(cachedFailed) + "; showing previously loaded list."
            : "Could not refresh " + formatList(cachedFailed) + " models; showing previously loaded list. "
              + formatList(uncachedFailed) + " models could not load.";
        } else if (cachedFailed.length) {
          detail = "Could not refresh " + formatList(cachedFailed) + " models. Showing previously loaded list.";
        } else if (selectedFailed) {
          detail = formatList(uncachedFailed) + " models could not load. " + keptChoicesPhrase();
        } else {
          detail = formatList(uncachedFailed) + " models could not load.";
        }
        if (reasoningUnavailable) {
          detail += " Could not load reasoning levels for " + providers[preference.client] + ".";
        } else if (missingInLoadedCatalog) {
          detail += " Saved model is not in the current " + providers[preference.client] + " catalog.";
        } else if (missingSavedEffort && !selectedFailed) {
          detail += effortUnsupported ? " This model does not support custom reasoning levels." : " Saved reasoning level is not listed for this model.";
        }
        status.textContent = prefix + detail;
      } else if (reasoningUnavailable) {
        status.textContent = prefix + "Could not load reasoning levels for " + providers[preference.client] + ". "
          + (preference.effort ? "Keeping saved reasoning level." : "Refresh models to try again.");
      } else if (missingInLoadedCatalog) {
        status.textContent = prefix + "Saved model is not in the current " + providers[preference.client] + " catalog."
          + (preference.effort ? " Keeping saved model and reasoning level." : "");
      } else if (missingSavedEffort) {
        status.textContent = prefix + (effortUnsupported
          ? "This model does not support custom reasoning levels. Keeping saved choice."
          : "Saved reasoning level is not listed for this model.");
      } else if (savedNotice) {
        status.textContent = "Saved for new drafts on this device.";
      } else if (refreshedNotice) {
        status.textContent = "Models refreshed.";
      } else {
        status.textContent = "All providers loaded.";
      }
      toggleClass(status, "is-warning", hasWarning);
      toggleClass(status, "settings-field-saved", !hasWarning && !refreshing && savedNotice);
      toggleClass(statusRow, "is-warning", hasWarning);
      syncFieldDescriptions();
      onState?.(hasWarning || preference.yolo ? "warning" : (!refreshing && savedNotice) ? "saved" : "");
    }
    function renderModels() {
      model.replaceChildren();
      let missingSavedModel = false;
      for (const [client, label] of Object.entries(providers)) {
        const group = document.createElement("optgroup"); group.label = label;
        group.append(option(label + " configured model", modelValue(client, "")));
        const models = catalogs.get(client) || [];
        for (const item of models) group.append(option(item.displayName || item.model, modelValue(client, item.model)));
        if (preference.client === client && preference.model && !models.some(item => item.model === preference.model)) {
          missingSavedModel = true;
          group.append(option(preference.model, modelValue(client, preference.model)));
        }
        model.append(group);
      }
      model.value = modelValue(preference.client, preference.model);
      model.disabled = false;
      permissions.value = preference.yolo ? "full" : "default";
      permissions.disabled = false;
      if (modelNote) {
        const showNote = missingSavedModel && loadedOnce && !failures.has(preference.client);
        modelNote.textContent = showNote ? "Saved · not in current catalog" : "";
        setHidden(modelNote, !showNote);
      }
      updatePermissionDescription();
      syncFieldDescriptions();
    }
    async function renderEfforts() {
      const current = ++revision, selected = {...preference};
      reasoningUnavailable = false;
      currentEffortItem = null;
      currentEffortLevels = [];
      missingSavedEffort = false;
      effortUnsupported = false;
      effort.replaceChildren(option("Loading reasoning levels…", "")); effort.disabled = true;
      setHidden(effortNote, true);
      if (effortNote) effortNote.textContent = "";
      try {
        let item = (catalogs.get(selected.client) || []).find(item => item.model === selected.model);
        if (!selected.model) {
          const effective = await api("session-defaults", {client: selected.client, cwd: config.cwd, model: null});
          item = effective.model && (catalogs.get(selected.client) || []).find(item => item.model === effective.model || item.resolvedModel === effective.model);
        }
        if (current !== revision) return;
        const levels = item?.supportedReasoningEfforts || [];
        currentEffortItem = item || null;
        currentEffortLevels = levels;
        effort.replaceChildren(option(levels.length || !item ? "Model default" : "Not configurable", ""));
        for (const level of levels) effort.append(option(level.reasoningEffort, level.reasoningEffort));
        const missingEffort = Boolean(preference.effort && !levels.some(level => level.reasoningEffort === preference.effort));
        if (missingEffort) effort.append(option(preference.effort, preference.effort));
        effort.value = preference.effort || "";
        effort.disabled = !levels.length && !preference.effort;
        syncEffortNote();
        if (loadedOnce || failures.has(selected.client) || missingSavedEffort) syncStatus();
        else syncFieldDescriptions();
      } catch (error) {
        if (current !== revision) return;
        reasoningUnavailable = true;
        currentEffortItem = null;
        currentEffortLevels = [];
        effort.replaceChildren(option("Model default", ""));
        if (preference.effort) effort.append(option(preference.effort, preference.effort));
        effort.value = preference.effort || "";
        effort.disabled = !preference.effort;
        syncStatus();
      }
    }
    function save(next) {
      const cutoff = errorSnapshot?.();
      try {
        preference = write(next);
        savedNotice = true;
        refreshedNotice = false;
        clearError?.(cutoff);
        updatePermissionDescription();
        syncEffortNote();
        syncStatus();
        return true;
      } catch {
        savedNotice = false;
        report(Error("Could not save New button defaults. Allow local storage and try again."));
        renderModels();
        renderEfforts();
        return false;
      }
    }
    model.onchange = () => {
      const [client, selected] = JSON.parse(model.value);
      save({...preference, client, model: selected || null, effort: null});
      renderModels();
      renderEfforts();
    };
    effort.onchange = () => {
      save({...preference, effort: effort.value || null});
    };
    permissions.onchange = () => { save({...preference, yolo: permissions.value === "full"}); };
    async function refresh(manual = false) {
      refreshing = true;
      $("refresh-new-session-models").disabled = true;
      syncStatus();
      await Promise.all(Object.keys(providers).map(async client => {
        try { catalogs.set(client, (await api("models?client=" + encodeURIComponent(client))).data || []); failures.delete(client); }
        catch (error) { failures.set(client, error); }
        renderModels();
        if (client === preference.client) await renderEfforts();
      }));
      loadedOnce = true;
      refreshing = false;
      refreshedNotice = Boolean(manual && failures.size === 0 && !reasoningUnavailable);
      renderModels();
      syncStatus();
      $("refresh-new-session-models").disabled = false;
    }
    $("refresh-new-session-models").onclick = () => { savedNotice = false; return refresh(true); };
    renderModels();
    return refresh(false);
  }
  globalThis.NewSessionDefaults = {read, write, mount};
})();

/* The Antigravity automatic-compaction threshold, saved on the Mac for every device. */
(() => {
  "use strict";
  const format = value => Number(value).toLocaleString("en-US");
  // Accepts "750000", "750,000", "750 000" and "750_000"; anything else is null.
  function parse(text) {
    const digits = String(text ?? "").trim().replace(/[\s,_]/g, "");
    return /^\d{1,9}$/.test(digits) ? Number(digits) : null;
  }
  function mount({document, api, settings, report, clearError, errorSnapshot, onState, beginAsync, finishAsync}) {
    const $ = id => document.getElementById(id);
    const section = $("antigravity-compaction-settings"), enabled = $("antigravity-compaction-enabled");
    const tokens = $("antigravity-compaction-tokens"), status = $("antigravity-compaction-status");
    const reset = $("antigravity-compaction-default"), scope = $("antigravity-compaction-scope");
    const OFF = "Off. Conversations compact only when you ask.";
    let saved = settings, saving = false, lastCommittedText = null;
    const toggleClass = (node, name, active) => {
      if (!node?.classList) return;
      if (active) node.classList.add(name);
      else node.classList.remove(name);
    };
    const invalid = message => {
      tokens.setAttribute("aria-invalid", "true");
      toggleClass(status, "settings-field-saved", false);
      status.classList.add("settings-field-error");
      status.textContent = message;
      lastCommittedText = tokens.value;
      onState?.("error");
    };
    function render(message, kind = "idle") {
      const override = saved.environment_tokens;
      const foreignFocus = typeof document.activeElement !== "undefined" && document.activeElement &&
        document.activeElement !== document.body && document.activeElement !== document.documentElement &&
        !section.contains?.(document.activeElement) ? document.activeElement : null;
      const foreignTopBefore = foreignFocus?.getBoundingClientRect ? foreignFocus.getBoundingClientRect().top : null;
      section.hidden = false;
      tokens.removeAttribute("aria-invalid");
      status.classList.remove("settings-field-error");
      toggleClass(status, "settings-field-saved", kind === "saved");
      if (scope) {
        scope.textContent = override != null ? "Mac environment override" : "Every device";
        toggleClass(scope, "is-override", override != null);
      }
      // While saving, the controls keep showing the user's pending choice.
      if (!saving) {
        enabled.checked = override == null ? saved.enabled : override > 0;
        tokens.value = format(override || saved.threshold_tokens);
        lastCommittedText = tokens.value;
      }
      enabled.disabled = saving || override != null;
      tokens.disabled = saving || override != null || !saved.enabled;
      reset.disabled = saving || override != null || (saved.enabled && !saved.custom);
      if (override != null) {
        status.textContent = override ? "This Mac’s AGENT_COORD_ANTIGRAVITY_AUTO_COMPACT_TOKENS variable sets the threshold to " + format(override) + " tokens."
          : "This Mac’s AGENT_COORD_ANTIGRAVITY_AUTO_COMPACT_TOKENS variable turns automatic compaction off.";
        onState?.("warning");
      } else if (message) {
        status.textContent = message;
        if (kind === "error") status.classList.add("settings-field-error");
        onState?.(kind === "error" ? "error" : kind === "saved" ? "saved" : "");
      } else if (!saved.enabled) {
        status.textContent = OFF;
        onState?.("");
      } else {
        status.textContent = saved.custom ? "The default is " + format(saved.default_tokens) + " tokens." : "Using the default.";
        onState?.("");
      }
      if (foreignTopBefore !== null && foreignFocus?.getBoundingClientRect && typeof globalThis.scrollBy === "function") {
        const shift = foreignFocus.getBoundingClientRect().top - foreignTopBefore;
        if (Math.abs(shift) > 0.5) globalThis.scrollBy(0, shift);
      }
    }
    async function save(change, message, initiator) {
      const token = beginAsync?.(initiator, status);
      const cutoff = errorSnapshot?.();
      saving = true; render("Saving…", "saving");
      try {
        saved = await api("antigravity/compaction", change);
        saving = false;
        const text = typeof message === "function" ? message(saved) : message;
        const kind = /^Off\./.test(text) ? "idle" : "saved";
        render(text, kind);
        clearError?.(cutoff);
        finishAsync?.(token, {initiator, statusNode: status, failed: false});
        return true;
      } catch (error) {
        saving = false;
        render("Not saved. The previous setting still applies.", "error");
        report(error);
        finishAsync?.(token, {initiator, statusNode: status, failed: true});
        return false;
      }
    }
    function commit() {
      if (saving || tokens.disabled) return;
      if (lastCommittedText !== null && tokens.value === lastCommittedText) return;
      const value = parse(tokens.value), {minimum_tokens: low, maximum_tokens: high} = saved;
      if (value === null || value < low || value > high) {
        const applied = saved.threshold_tokens != null ? " Still using " + format(saved.threshold_tokens) + " tokens." : "";
        return invalid("Enter a number from " + format(low) + " to " + format(high) + "." + applied);
      }
      if (value === saved.threshold_tokens) return render();
      save({threshold_tokens: value}, "Saved. Compacts at " + format(value) + " tokens on every device.", tokens);
    }
    tokens.addEventListener("input", () => { lastCommittedText = null; });
    tokens.addEventListener("change", commit);
    tokens.addEventListener("keydown", event => { if (event.key === "Enter") { event.preventDefault(); commit(); } });
    enabled.onchange = () => save({enabled: enabled.checked},
      next => next.enabled ? "On. Compacts at " + format(next.threshold_tokens) + " tokens." : OFF, enabled);
    reset.onclick = () => save({enabled: true, threshold_tokens: null},
      next => "Saved. Using the default of " + format(next.default_tokens) + " tokens.", reset);
    render();
    return {render, commit};
  }
  globalThis.AntigravityCompactionSettings = {parse, format, mount};
})();

/* The same preferences surface is used by the browser and native Settings window. */
(() => {
  "use strict";
  if (typeof document === "undefined" || !document.getElementById("close-settings")) return;
  const $ = id => document.getElementById(id);
  let token = null;

  /* Focus continuity and scroll preservation across height changes and delayed saves. */
  const headerBottom = () => document.querySelector?.(".settings-header")?.getBoundingClientRect?.().bottom || 0;
  function syncHeaderOffset() {
    const header = document.querySelector?.(".settings-header");
    const height = header?.getBoundingClientRect?.().height || 0;
    if (height > 0 && document.documentElement?.style?.setProperty) {
      document.documentElement.style.setProperty("--settings-sticky-top", Math.ceil(height) + "px");
    }
  }
  const isNodeVisible = node => {
    if (!node?.getBoundingClientRect) return false;
    const rect = node.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && rect.top >= headerBottom() - 0.5 && rect.bottom <= (window.innerHeight || 0) + 0.5;
  };
  let lastViewport = {width: window.innerWidth || 0, height: window.innerHeight || 0};
  let focusedNode = null, focusedWasVisible = false, asyncSeq = 0;
  let focusOwnsTracking = false, pinnedJump = null, programmaticScrollUntil = 0, lastScrollY = window.scrollY || 0;
  const pendingOps = new Map();

  function markInterrupted(excludeNode) {
    for (const op of pendingOps.values()) {
      if (!excludeNode || op.initiator !== excludeNode) op.interrupted = true;
    }
  }

  function keepNodeInView(node, companion) {
    if (!node?.getBoundingClientRect || typeof window.scrollBy !== "function") return;
    const topBound = headerBottom() + 8;
    const bottomBound = (window.innerHeight || 0) - 8;
    if (bottomBound <= topBound) return;
    const rect = node.getBoundingClientRect();
    let top = rect.top, bottom = rect.bottom;
    if (companion?.getBoundingClientRect && !companion.hidden) {
      const compRect = companion.getBoundingClientRect();
      if (compRect.height > 0) {
        const unionHeight = Math.max(bottom, compRect.bottom) - Math.min(top, compRect.top);
        if (unionHeight <= bottomBound - topBound) {
          top = Math.min(top, compRect.top);
          bottom = Math.max(bottom, compRect.bottom);
        }
      }
    }
    if (top < topBound) window.scrollBy(0, top - topBound);
    else if (bottom > bottomBound) window.scrollBy(0, bottom - bottomBound);
  }

  function beginAsync(initiator) {
    const id = ++asyncSeq;
    const active = document.activeElement;
    const wasFocused = Boolean(initiator && (active === initiator || active?.contains?.(initiator)));
    const wasVisible = isNodeVisible(initiator);
    pendingOps.set(id, {initiator, wasFocused, wasVisible, interrupted: false});
    return id;
  }

  function finishAsync(id, {initiator, statusNode} = {}) {
    const op = pendingOps.get(id);
    pendingOps.delete(id);
    if (!op || op.interrupted) return;
    const active = document.activeElement;
    const userMovedElsewhere = Boolean(active && active !== document.body && active !== document.documentElement && active !== initiator);
    if (userMovedElsewhere) return;
    if (op.wasFocused && initiator && !initiator.disabled) {
      try { initiator.focus({preventScroll: true}); } catch {}
    }
    if (op.wasVisible || op.wasFocused) keepNodeInView(initiator, statusNode);
  }

  if (typeof document.addEventListener === "function" && typeof window.addEventListener === "function") {
    document.addEventListener("focusin", event => {
      const target = event.target;
      focusedNode = target;
      markInterrupted(target);
      if (target?.closest?.(".settings-section")) {
        pinnedJump = null;
        focusOwnsTracking = true;
      }
      if (target?.getBoundingClientRect) {
        const rect = target.getBoundingClientRect();
        const topBound = headerBottom() + 4;
        if (rect.height > 0 && rect.top < topBound && !target.closest?.(".settings-header, .settings-rail")) {
          programmaticScrollUntil = Date.now() + 80;
          window.scrollBy?.(0, rect.top - topBound);
        }
        focusedWasVisible = isNodeVisible(target);
      } else {
        focusedWasVisible = false;
      }
      syncActiveSection();
    });
    document.addEventListener("pointerdown", event => { markInterrupted(event.target); }, {passive: true});
    document.addEventListener("keydown", event => {
      if (event.key === "Tab" || event.key === "Escape") markInterrupted(null);
    }, {capture: true});
    window.addEventListener("wheel", () => {
      markInterrupted(null);
      focusOwnsTracking = false;
      pinnedJump = null;
    }, {passive: true});
    window.addEventListener("touchmove", () => {
      markInterrupted(null);
      focusOwnsTracking = false;
      pinnedJump = null;
    }, {passive: true});
    window.addEventListener("scroll", () => {
      const w = window.innerWidth || 0, h = window.innerHeight || 0;
      const y = window.scrollY || 0;
      if (w !== lastViewport.width || h !== lastViewport.height) return;
      const moved = Math.abs(y - lastScrollY) > 2;
      lastScrollY = y;
      if (moved && Date.now() > programmaticScrollUntil) {
        focusOwnsTracking = false;
        if (pinnedJump && Math.abs(y - pinnedJump.scrollY) > 6) pinnedJump = null;
      }
      if (focusedNode && document.activeElement === focusedNode) focusedWasVisible = isNodeVisible(focusedNode);
      syncActiveSection();
    }, {passive: true});
    window.addEventListener("resize", () => {
      syncHeaderOffset();
      const w = window.innerWidth || 0, h = window.innerHeight || 0;
      const sizeChanged = w !== lastViewport.width || h !== lastViewport.height;
      lastViewport = {width: w, height: h};
      if (sizeChanged && focusedWasVisible && focusedNode && document.activeElement === focusedNode) {
        if (!isNodeVisible(focusedNode)) {
          programmaticScrollUntil = Date.now() + 80;
          keepNodeInView(focusedNode);
        }
        focusedWasVisible = isNodeVisible(focusedNode);
      }
      if (sizeChanged) {
        pinnedJump = null;
        syncActiveSection();
      }
    });
    if (typeof ResizeObserver === "function") {
      const headerEl = document.querySelector?.(".settings-header");
      if (headerEl) new ResizeObserver(() => syncHeaderOffset()).observe(headerEl);
      const mainEl = document.querySelector?.(".settings-content");
      if (mainEl) new ResizeObserver(() => syncActiveSection()).observe(mainEl);
    }
    syncHeaderOffset();
  }

  /* Section navigation rail (desktop/tablet) and live section switcher (phone). */
  const navIcons = {
    compose: '<path d="M12 5v14M5 12h14"/>',
    compact: '<path d="M4 12h16M8 8l4 4 4-4M8 16l4-4 4 4"/>',
    status: '<path d="m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5Z"/>',
    appearance: '<circle cx="12" cy="12" r="5"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2"/>',
    bell: '<path d="M6 9a6 6 0 0 1 12 0c0 5 2 6 2 6H4s2-1 2-6"/><path d="M10 19a2 2 0 0 0 4 0"/>',
    file: '<path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/><path d="M14 3v5h5"/>',
    speech: '<path d="M11 6 6 10H3v4h3l5 4Z"/><path d="M15.5 9.5a4 4 0 0 1 0 5M18.5 7a7.5 7.5 0 0 1 0 10"/>',
    metrics: '<path d="M5 19V11M12 19V5M19 19v-8"/>',
    remote: '<rect x="7" y="3" width="10" height="18" rx="2"/><path d="M11 18h2"/>',
  };
  const sectionStates = new Map();
  let activeSectionId = null;

  function visibleSections() {
    if (typeof document.querySelectorAll !== "function") return [];
    return [...document.querySelectorAll(".settings-section")].filter(section => !section.hidden && section.id);
  }

  function jumpToSection(sectionId) {
    const target = $(sectionId);
    if (!target || target.hidden) return;
    syncHeaderOffset();
    focusOwnsTracking = false;
    activeSectionId = sectionId;
    applyActiveSection(sectionId);
    const viewBottom = window.innerHeight || 0;
    const maxScroll = Math.max(0, (document.documentElement?.scrollHeight || 0) - viewBottom);
    const rectTop = target.getBoundingClientRect?.().top;
    if (typeof window.scrollTo === "function" && typeof rectTop === "number") {
      const destY = Math.max(0, Math.min(maxScroll, Math.round((window.scrollY || 0) + rectTop - headerBottom() - 12)));
      pinnedJump = {id: sectionId, scrollY: destY};
      programmaticScrollUntil = Date.now() + 80;
      lastScrollY = destY;
      window.scrollTo({top: destY, behavior: "auto"});
    } else if (typeof target.scrollIntoView === "function") {
      pinnedJump = {id: sectionId, scrollY: window.scrollY || 0};
      programmaticScrollUntil = Date.now() + 80;
      target.scrollIntoView({block: "start", behavior: "auto"});
    }
  }

  function applyActiveSection(sectionId) {
    const rail = $("settings-nav");
    if (rail?.querySelectorAll) {
      for (const item of rail.querySelectorAll(".settings-nav-item")) {
        if (item.dataset.section === sectionId) item.setAttribute("aria-current", "location");
        else item.removeAttribute("aria-current");
      }
    }
    const jump = $("settings-section-jump");
    if (jump && sectionId && jump.value !== sectionId) jump.value = sectionId;
  }

  function syncActiveSection() {
    const sections = visibleSections();
    if (!sections.length) return;
    const viewTop = headerBottom(), viewBottom = window.innerHeight || 0;
    const y = window.scrollY || 0;
    if (pinnedJump && Math.abs(y - pinnedJump.scrollY) <= 6 && sections.some(s => s.id === pinnedJump.id)) {
      if (pinnedJump.id !== activeSectionId) {
        activeSectionId = pinnedJump.id;
        applyActiveSection(pinnedJump.id);
      }
      return;
    }
    if (focusOwnsTracking) {
      const activeEl = document.activeElement;
      const focusedSection = activeEl?.closest?.(".settings-section");
      if (focusedSection && !focusedSection.hidden && focusedSection.id && activeEl.getBoundingClientRect) {
        const r = activeEl.getBoundingClientRect();
        if (r.height > 0 && r.bottom > viewTop && r.top < viewBottom) {
          if (focusedSection.id !== activeSectionId) {
            activeSectionId = focusedSection.id;
            applyActiveSection(focusedSection.id);
          }
          return;
        }
      }
    }
    let current = sections[0].id;
    const maxScroll = Math.max(0, (document.documentElement?.scrollHeight || 0) - viewBottom);
    const readingHeight = Math.max(1, viewBottom - viewTop);
    if (y <= 4) {
      current = sections[0].id;
    } else if (maxScroll > 4 && y >= maxScroll - 4) {
      current = sections.at(-1).id;
    } else {
      const readingLine = viewTop + Math.min(72, Math.max(24, readingHeight * 0.14));
      let topIdx = 0;
      for (let i = 0; i < sections.length; i++) {
        const rect = sections[i].getBoundingClientRect?.();
        if (!rect) continue;
        if (rect.top <= readingLine) topIdx = i;
      }
      const topSection = sections[topIdx];
      const topRect = topSection.getBoundingClientRect?.();
      const topHeadingRect = topSection.querySelector?.("h2")?.getBoundingClientRect?.();
      const nextSection = sections[topIdx + 1];
      const nextRect = nextSection?.getBoundingClientRect?.();
      // If the top section's heading has scrolled above the header and only its tail remains
      // while the next section sits completely framed inside the viewport, track the framed section.
      if (topHeadingRect && topRect && nextRect &&
          topHeadingRect.bottom < viewTop &&
          (topRect.bottom - viewTop) < readingHeight * 0.4 &&
          nextRect.top >= viewTop && nextRect.bottom <= viewBottom) {
        current = nextSection.id;
      } else {
        current = topSection.id;
      }
    }
    if (current !== activeSectionId) {
      activeSectionId = current;
      applyActiveSection(current);
    }
  }

  function setSectionState(sectionId, state) {
    sectionStates.set(sectionId, state || "");
    const button = $("settings-nav")?.querySelector?.(`.settings-nav-item[data-section="${sectionId}"]`);
    if (button) {
      if (state) button.dataset.state = state;
      else delete button.dataset.state;
    }
  }

  function rebuildNavigation() {
    const rail = $("settings-nav"), jump = $("settings-section-jump");
    if (!rail || !jump || typeof document.querySelectorAll !== "function") return;
    const sections = visibleSections();
    const railButtons = [], jumpOptions = [];
    for (const section of sections) {
      const heading = section.querySelector("h2")?.textContent?.trim() || section.dataset.navLabel || section.id;
      const shortLabel = section.dataset.navLabel || heading;
      const iconSvg = navIcons[section.dataset.navIcon] || navIcons.compose;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "settings-nav-item";
      button.dataset.section = section.id;
      const state = sectionStates.get(section.id);
      if (state) button.dataset.state = state;
      button.innerHTML = `<svg class="settings-nav-icon" viewBox="0 0 24 24" aria-hidden="true">${iconSvg}</svg><span class="settings-nav-label"></span><span class="settings-nav-dot" aria-hidden="true"></span>`;
      button.querySelector(".settings-nav-label").textContent = shortLabel;
      button.onclick = () => jumpToSection(section.id);
      railButtons.push(button);

      const opt = document.createElement("option");
      opt.value = section.id;
      opt.textContent = shortLabel;
      jumpOptions.push(opt);
    }
    rail.replaceChildren(...railButtons);
    jump.replaceChildren(...jumpOptions);
    jump.onchange = () => jumpToSection(jump.value);
    activeSectionId = null;
    syncHeaderOffset();
    syncActiveSection();
  }

  function attachPanelScope(sectionId, label) {
    const section = $(sectionId);
    if (!section || !label || typeof section.querySelector !== "function") return;
    const heading = section.querySelector("h2");
    if (!heading) return;
    let badge = section.querySelector(":scope > .settings-section-head > .settings-scope, .remote-access-heading > .settings-scope");
    if (!badge) {
      badge = document.createElement("span");
      badge.className = "settings-scope";
      const head = heading.parentElement?.classList?.contains("remote-access-heading")
        ? heading.parentElement
        : document.createElement("div");
      if (head !== heading.parentElement) {
        head.className = "settings-section-head";
        heading.before(head);
        head.append(heading);
      }
      head.append(badge);
      if (!section.querySelector(":scope > .settings-panel-body")) {
        const body = document.createElement("div");
        body.className = "settings-group settings-panel-body";
        const siblings = [...section.children].filter(child => child !== head);
        if (siblings.length) {
          body.append(...siblings);
          section.append(body);
        }
      }
    }
    badge.textContent = label;
  }

  // Settings failures reach the runtime's alert ledger as well as the banner;
  // an error response the server already recorded is not reported again.
  const alerts = typeof createErrorAlertReporter === "function" ? createErrorAlertReporter({
    context: () => ({page: location.pathname}),
    send: alert => token && fetch("/api/browser/diagnostics/errors", {method: "POST", cache: "no-store", keepalive: true,
      headers: {"Content-Type": "application/json", "X-Agent-Coord-Token": token}, body: JSON.stringify(alert)}),
  }) : null;
  let errorSeq = 0;
  const activeErrors = new Map();
  const errorSnapshot = () => errorSeq;
  function syncErrorBanner() {
    const banner = $("settings-error");
    if (!banner) return;
    const latest = [...activeErrors.values()].at(-1) || null;
    const nextHidden = !latest;
    const nextText = latest ? latest.message : "";
    if (banner.hidden === nextHidden && banner.textContent === nextText) return;
    const anchor = document.activeElement && document.activeElement !== document.body && document.activeElement !== document.documentElement
      ? document.activeElement : null;
    const ref = anchor || ((window.scrollY || 0) > 0
      ? visibleSections().find(section => (section.getBoundingClientRect?.().bottom || 0) > headerBottom() + 4)
      : null);
    const refTopBefore = ref?.getBoundingClientRect ? ref.getBoundingClientRect().top : null;
    banner.textContent = nextText;
    banner.hidden = nextHidden;
    if (typeof window.scrollBy === "function" && refTopBefore !== null && ref?.getBoundingClientRect) {
      const shift = ref.getBoundingClientRect().top - refTopBefore;
      if (Math.abs(shift) > 0.5) window.scrollBy(0, shift);
    }
  }
  const reportFor = (source, error) => {
    alerts?.toast(error);
    const id = ++errorSeq;
    const key = source || ("unowned:" + id);
    activeErrors.delete(key);
    activeErrors.set(key, {id, message: error.message || String(error)});
    syncErrorBanner();
    return id;
  };
  const clearErrorFor = (source, throughSeq = errorSeq) => {
    if (!source || !activeErrors.has(source)) return;
    const cutoff = typeof throughSeq === "number" ? throughSeq : errorSeq;
    if (activeErrors.get(source).id > cutoff) return;
    activeErrors.delete(source);
    syncErrorBanner();
  };
  const report = error => reportFor(null, error);
  const desktop = window.agentCoordDesktop;
  $("close-settings").onclick = () => {
    if (desktop?.closeSettings) desktop.closeSettings().catch(report);
    else if (window.parent !== window) window.parent.postMessage({type: "ribbon-field-close-settings"}, location.origin);
    else if (window.opener) window.close();
    else location.href = "/";
  };
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape" || event.defaultPrevented || event.isComposing) return;
    // Let nested dialogs and choice controls cancel their own interaction first.
    if (document.querySelector("dialog[open]") ||
        event.target?.closest?.('select, [role="combobox"][aria-expanded="true"]')) return;
    event.preventDefault(); event.stopPropagation(); $("close-settings").click();
  }, {capture: true});

  const themeSelect = $("settings-theme"), appearanceStatus = $("appearance-status");
  if (themeSelect?.addEventListener && appearanceStatus) {
    themeSelect.addEventListener("change", () => {
      appearanceStatus.textContent = "Applied on this device.";
      appearanceStatus.hidden = false;
      appearanceStatus.classList?.add?.("settings-field-saved");
      setSectionState("appearance-section", "saved");
    });
  }

  async function boot() {
    const response = await fetch("/api/browser/config", {cache: "no-store"});
    if (!response.ok) throw Error("Could not load Settings. Reload to try again.");
    const config = await response.json();
    token = config.token;
    async function request(prefix, path, body) {
      const options = {cache: "no-store"};
      if (body !== undefined) Object.assign(options, {method: "POST", headers: {"Content-Type": "application/json", "X-Agent-Coord-Token": config.token}, body: JSON.stringify(body)});
      const response = await fetch(prefix + path, options), data = await response.json();
      if (!response.ok) throw Object.assign(Error(data.error || "Could not update Settings."), {status: response.status, path,
        alertRecorded: response.headers?.get?.("X-Agent-Coord-Alert-Recorded") === "1"});
      return data;
    }
    const api = (path, body) => request("/api/browser/", path, body);
    NewSessionDefaults.mount({document, api, config,
      report: error => reportFor("new-session-defaults", error),
      clearError: cutoff => clearErrorFor("new-session-defaults", cutoff),
      errorSnapshot,
      onState: state => setSectionState("new-session-defaults-section", state)}).catch(error => reportFor("new-session-defaults", error));
    if (config.antigravityCompaction)
      AntigravityCompactionSettings.mount({document, api, settings: config.antigravityCompaction,
        report: error => reportFor("antigravity-compaction", error),
        clearError: cutoff => clearErrorFor("antigravity-compaction", cutoff),
        errorSnapshot,
        onState: state => setSectionState("antigravity-compaction-settings", state), beginAsync, finishAsync});
    window.agentCoordJev.mountSettings($("jev-settings"), config);
    if (!config.remote) attachPanelScope("jev-settings", "This Mac");
    if (!config.remote) {
      const metrics = await api("launch-metrics");
      if (metrics.available) {
        $("launch-metrics-settings").hidden = false;
        const toggle = $("launch-metrics-enabled"), metricsStatus = $("launch-metrics-status");
        toggle.checked = metrics.enabled;
        toggle.onchange = async () => {
          const op = beginAsync(toggle);
          const cutoff = errorSnapshot();
          toggle.disabled = true;
          if (metricsStatus) {
            metricsStatus.classList?.remove?.("settings-field-error", "settings-field-saved");
            metricsStatus.textContent = "Saving…";
          }
          try {
            const next = await api("launch-metrics", {enabled: toggle.checked});
            toggle.checked = next.enabled;
            toggle.disabled = false;
            if (metricsStatus) {
              metricsStatus.textContent = next.enabled
                ? "Saved. Sharing anonymous usage milestones on this Mac."
                : "Saved. Stopped new events and cleared unsent events on this Mac.";
              metricsStatus.classList?.add?.("settings-field-saved");
            }
            setSectionState("launch-metrics-settings", "saved");
            clearErrorFor("launch-metrics", cutoff);
            finishAsync(op, {initiator: toggle, statusNode: metricsStatus, failed: false});
          } catch (error) {
            toggle.checked = !toggle.checked;
            toggle.disabled = false;
            if (metricsStatus) {
              metricsStatus.textContent = "Not saved. The previous setting still applies.";
              metricsStatus.classList?.add?.("settings-field-error");
            }
            setSectionState("launch-metrics-settings", "error");
            reportFor("launch-metrics", error);
            finishAsync(op, {initiator: toggle, statusNode: metricsStatus, failed: true});
          } finally {
            toggle.disabled = false;
          }
        };
      }
    }
    if (config.notificationPreferences) {
      const distinguish = $("standing-notifications"), standingStatus = $("standing-notifications-status");
      const standingRow = $("standing-notifications-row");
      let saved = config.notificationPreferences.distinguish_standing;
      distinguish.checked = saved;
      distinguish.disabled = false;
      $("standing-notifications-setting").hidden = false;
      if (standingRow) standingRow.hidden = false;
      distinguish.onchange = async () => {
        const op = beginAsync(distinguish);
        const cutoff = errorSnapshot();
        distinguish.disabled = true;
        if (standingStatus) {
          standingStatus.hidden = false;
          standingStatus.classList?.remove?.("settings-field-error", "settings-field-saved");
          standingStatus.textContent = "Saving…";
        }
        try {
          const preferences = await api("notifications/preferences", {distinguish_standing: distinguish.checked});
          saved = preferences.distinguish_standing;
          distinguish.checked = saved;
          distinguish.disabled = false;
          if (standingStatus) {
            standingStatus.textContent = "Saved on every device.";
            standingStatus.classList?.add?.("settings-field-saved");
          }
          setSectionState("notifications-section", "saved");
          clearErrorFor("standing-notifications", cutoff);
          finishAsync(op, {initiator: distinguish, statusNode: standingStatus, failed: false});
        } catch (error) {
          distinguish.checked = saved;
          distinguish.disabled = false;
          if (standingStatus) {
            standingStatus.textContent = "Not saved. The previous setting still applies.";
            standingStatus.classList?.add?.("settings-field-error");
          }
          setSectionState("notifications-section", "error");
          reportFor("standing-notifications", error);
          finishAsync(op, {initiator: distinguish, statusNode: standingStatus, failed: true});
        } finally {
          distinguish.checked = saved;
          distinguish.disabled = false;
        }
      };
    }
    // The iPhone wrapper already owns APNs permission and device registration.
    const nativePhone = config.remote && window.parent.document.querySelector("#native-notification-style");
    const notificationButton = $("notifications"), notificationAvailability = $("notification-availability");
    const notificationActions = notificationButton?.closest?.(".settings-actions") || notificationButton?.parentElement || null;
    const notificationControls = notificationAvailability?.closest?.(".settings-device-alert-controls") || notificationActions?.parentElement || null;
    const setUnavailableStyle = active => {
      if (!notificationControls?.classList) return;
      if (active) notificationControls.classList.add("is-unavailable");
      else notificationControls.classList.remove("is-unavailable");
    };
    const setNotificationDescription = ids => {
      const joined = ids.filter(Boolean).join(" ");
      if (joined) notificationButton?.setAttribute?.("aria-describedby", joined);
    };
    if (nativePhone) {
      notificationButton.hidden = true;
      if (notificationActions) notificationActions.hidden = true;
      if (notificationAvailability) notificationAvailability.hidden = true;
      setUnavailableStyle(false);
      $("notification-description").textContent = "Manage iPhone notifications in Connection settings.";
    } else if (config.remote) {
      const pushState = {phase: "loading", info: null};
      const pushApi = async (path, body) => {
        const cutoff = errorSnapshot();
        if (path === "push/status") pushState.phase = "loading";
        try {
          const result = await api(path, body);
          if (path === "push/status" || path === "push/subscribe" || path === "push/unsubscribe") {
            pushState.info = result;
            pushState.phase = "ready";
          }
          clearErrorFor("notifications", cutoff);
          return result;
        } catch (error) {
          if (path === "push/status") {
            pushState.info = null;
            pushState.phase = "failed";
          }
          throw error;
        }
      };
      const notifications = new PhoneNotifications({button: notificationButton, api: pushApi, listen: false, selected: () => null,
        openThread: id => { location.href = "/#" + encodeURIComponent(id); }, onError: error => reportFor("notifications", error)});
      if (notifications.message && !notifications.message.id) notifications.message.id = "notification-client-status";
      const syncPhoneNotificationState = () => {
        const clientMessage = notifications.message;
        const clientText = clientMessage?.textContent?.trim() || "";
        const denied = window.Notification?.permission === "denied";
        clientMessage?.classList?.remove?.("settings-field-error");
        const setControlsMode = ({buttonHidden = false, unavailable = false, availabilityText = ""}) => {
          notificationButton.hidden = buttonHidden;
          setUnavailableStyle(unavailable);
          if (notificationAvailability) {
            notificationAvailability.textContent = availabilityText;
            notificationAvailability.hidden = !availabilityText;
          }
          const testVisible = Boolean(notifications.testButton && !notifications.testButton.hidden);
          if (notificationActions) notificationActions.hidden = buttonHidden && !testVisible && !clientText;
        };
        if (pushState.phase === "loading") {
          setControlsMode({buttonHidden: false, unavailable: false, availabilityText: "Checking phone notifications…"});
          setNotificationDescription(["notification-description", "notification-availability"]);
          return;
        }
        if (pushState.phase === "unsupported") {
          setControlsMode({buttonHidden: false, unavailable: false, availabilityText: ""});
          setNotificationDescription(["notification-description", clientText ? clientMessage?.id : ""]);
          return;
        }
        if (pushState.phase === "failed") {
          setControlsMode({buttonHidden: false, unavailable: false, availabilityText: ""});
          clientMessage?.classList?.add?.("settings-field-error");
          setNotificationDescription(["notification-description", clientText ? clientMessage?.id : ""]);
          return;
        }
        if (notifications.busy) {
          setControlsMode({buttonHidden: false, unavailable: false, availabilityText: ""});
          setNotificationDescription(["notification-description", clientText ? clientMessage?.id : ""]);
          return;
        }
        const info = pushState.info || notifications.info || null;
        const serverUnavailable = Boolean(info && !info.available);
        if (serverUnavailable && !denied) {
          setControlsMode({
            buttonHidden: true,
            unavailable: true,
            availabilityText: clientText ? "" : "Phone notifications are currently unavailable.",
          });
          setNotificationDescription(["notification-description", clientText ? clientMessage?.id : "notification-availability"]);
          return;
        }
        setControlsMode({buttonHidden: false, unavailable: false, availabilityText: ""});
        setNotificationDescription(["notification-description", clientText ? clientMessage?.id : ""]);
      };
      if (typeof notifications.render === "function") {
        const originalRender = notifications.render.bind(notifications);
        notifications.render = () => {
          originalRender();
          syncPhoneNotificationState();
        };
      }
      $("notification-description").textContent = "Background alerts for this device, including when Ribbon Field is closed.";
      syncPhoneNotificationState();
      notifications.start().then(() => {
        if (typeof notifications.supported === "function" && !notifications.supported()) pushState.phase = "unsupported";
        else if (pushState.phase === "loading") pushState.phase = "ready";
        syncPhoneNotificationState();
      }).catch(error => {
        pushState.phase = "failed";
        syncPhoneNotificationState();
        reportFor("notifications", error);
      });
    } else {
      const notifications = new TurnNotifications({button: notificationButton, api, listen: false, selected: () => null,
        openThread: id => { location.href = "/#" + encodeURIComponent(id); }, onError: error => reportFor("notifications", error)});
      const syncDesktopNotificationState = () => {
        if (!notificationAvailability) return;
        const guidance = notificationButton.disabled && notificationButton.title ? notificationButton.title : "";
        notificationAvailability.textContent = guidance;
        notificationAvailability.hidden = !guidance;
        setNotificationDescription(["notification-description", guidance ? "notification-availability" : ""]);
      };
      if (typeof notifications.render === "function") {
        const originalRender = notifications.render.bind(notifications);
        notifications.render = () => {
          originalRender();
          syncDesktopNotificationState();
        };
      }
      syncDesktopNotificationState();
    }
  function enhanceRemoteSpeechPanel(section) {
    if (!section || typeof section.querySelector !== "function") return;
    section.dataset.remoteReadonly = "true";
    const body = section.querySelector(".settings-panel-body") || section;
    const form = body.querySelector("form");
    if (!form) return;
    for (const name of ["base_url", "voice", "speed"]) {
      const control = form.elements?.[name] || form.querySelector?.(`[name="${name}"]`);
      if (control) control.disabled = true;
    }
    const submit = form.querySelector('button[type="submit"]');
    if (submit) {
      submit.hidden = true;
      submit.disabled = true;
    }
    if (!form.dataset?.remoteSubmitGuarded && typeof form.addEventListener === "function") {
      if (form.dataset) form.dataset.remoteSubmitGuarded = "true";
      form.addEventListener("submit", event => {
        event.preventDefault();
        event.stopImmediatePropagation?.();
        event.stopPropagation?.();
      }, {capture: true});
    }
    if (body.querySelector("details.settings-disclosure")) return;
    const paragraphs = [...body.children].filter(node => node.tagName === "P");
    if (paragraphs[0]) {
      paragraphs[0].textContent = "Read replies aloud on this device using the speaker button in a chat. Settings below are managed on your Mac and read-only here.";
    }
    if (paragraphs[1]) {
      const link = paragraphs[1].querySelector("a");
      const details = document.createElement("details");
      details.className = "settings-disclosure";
      const summary = document.createElement("summary");
      summary.textContent = "Mac setup instructions";
      const setup = document.createElement("p");
      if (link) {
        setup.append("Install and start ", link, " on your Mac, then configure its address in Ribbon Field Settings on that Mac. Keep the Mac awake when listening on this device.");
      } else {
        setup.textContent = paragraphs[1].textContent;
      }
      details.append(summary, setup);
      paragraphs[1].replaceWith(details);
    }
  }

  function syncDefaultsRowOrder() {
    const statusRow = $("new-session-defaults-status")?.closest?.(".settings-row-status");
    const permsRow = $("new-session-permissions")?.closest?.(".settings-row-permissions");
    const group = statusRow?.parentElement;
    if (!statusRow || !permsRow || !group || permsRow.parentElement !== group) return;
    const phone = typeof window.matchMedia === "function"
      ? window.matchMedia("(max-width: 640px)").matches
      : (window.innerWidth || 0) <= 640;
    const focused = document.activeElement;
    const keepFocus = focused && (statusRow.contains?.(focused) || permsRow.contains?.(focused)) ? focused : null;
    if (phone) {
      if (statusRow.previousElementSibling !== permsRow) permsRow.after(statusRow);
    } else if (statusRow.nextElementSibling !== permsRow) {
      permsRow.before(statusRow);
    }
    if (keepFocus && document.activeElement !== keepFocus) {
      keepFocus.focus?.({preventScroll: true});
    }
  }

  if (typeof window.matchMedia === "function") {
    const phoneQuery = window.matchMedia("(max-width: 640px)");
    phoneQuery.addEventListener?.("change", syncDefaultsRowOrder);
  }
  window.addEventListener?.("resize", syncDefaultsRowOrder);

  const speechMounted = window.agentCoordSpeech.mountSettings($("speech-settings"), config);
    attachPanelScope("speech-settings", config.remote ? "Managed on Mac" : "Every device");
    if (config.remote) enhanceRemoteSpeechPanel($("speech-settings"));
    speechMounted.then(() => {
      attachPanelScope("speech-settings", config.remote ? "Managed on Mac" : "Every device");
      if (config.remote) enhanceRemoteSpeechPanel($("speech-settings"));
    }).catch(error => {
      if (config.remote) enhanceRemoteSpeechPanel($("speech-settings"));
      reportFor("speech", error);
    });
    if (!config.remote) {
      $("remote-settings").hidden = false;
      const remote = new RemoteAccessPanel({document, container: $("remote-settings"), clipboard: navigator.clipboard,
        request: (path, body) => request("/api/remote/", path, body)});
      remote.open();
      attachPanelScope("remote-settings", "This Mac");
    }
    if (desktop?.fileEditor) {
      $("file-settings").hidden = false;
      const updateEditor = async action => {
        const cutoff = errorSnapshot();
        try {
          const editor = await desktop.fileEditor(action);
          $("file-editor-name").textContent = editor.name;
          $("file-editor-name").title = editor.path || "";
          $("reset-file-editor").disabled = !editor.path;
          clearErrorFor("file-editor", cutoff);
        } catch (error) { reportFor("file-editor", error); }
      };
      $("choose-file-editor").onclick = () => updateEditor("choose");
      $("reset-file-editor").onclick = () => updateEditor("reset");
      updateEditor("get");
    }
    syncDefaultsRowOrder();
    rebuildNavigation();
  }
  boot().catch(report);
})();
