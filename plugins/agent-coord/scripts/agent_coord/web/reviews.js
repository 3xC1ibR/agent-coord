"use strict";
(() => {
  const standard = "Identify material errors, missed requirements, unsupported claims, and assumptions that could change the result. Explain consequences and actionable corrections or checks. Return no findings when none are material. Ignore stylistic preferences unless requested.";
  const phases = {draft: "Drafting", review: "Reviewing", revise: "Revising", recheck: "Rechecking"};
  function element(document, tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  class ReviewUI {
    constructor({document, api, onError, reportError, changed}) {
      Object.assign(this, {document, api, onError, reportError, changed});
      this.settings = new Map(); this.requests = new Map();
      this.button = element(document, "button", "Review", "quiet"); this.button.type = "button";
      document.getElementById("schedule-prompt").before(this.button);
      this.button.setAttribute("aria-haspopup", "dialog");
      this.button.onclick = () => this.configure().catch(onError);
      this.dialog = element(document, "dialog", "", "review-dialog"); document.body.append(this.dialog);
      this.dialog.setAttribute("aria-label", "Review this request");
    }
    renderLauncher(inOptions = this.button.closest?.("#composer-tools:popover-open:not(#dispatcher-dock *)")) {
      const enabled = this.settings.has(this.key);
      if (inOptions) {
        this.button.removeAttribute("aria-pressed");
        this.button.textContent = enabled ? "Edit review…" : "Set up review…";
        if (enabled) this.button.append(element(this.document, "span", "On", "review-enabled"));
      } else {
        this.button.textContent = enabled ? "Review on ✓" : "Review";
        this.button.setAttribute("aria-pressed", String(enabled));
      }
    }
    render(detail, key) {
      this.detail = detail; this.key = key;
      const active = detail?.reviews?.some(run => run.active);
      this.button.hidden = !detail?.work_thread?.browser_session || detail?.work_thread?.dispatcher;
      this.button.disabled = !!active || !!detail?.running || detail?.work_thread?.attention === "archived";
      this.button.dataset.unavailable = !this.button.disabled ? "" : detail.work_thread?.attention === "archived"
        ? "Archived" : active ? "Review in progress" : "Turn in progress";
      this.renderLauncher();
      if (active) {
        const get = id => this.document.getElementById(id);
        get("stop").hidden = false; get("queue").hidden = true;
        get("send").textContent = "Update request ↑";
        get("composer-hint").textContent = "Sending an update stops this review. Enable Review again for a new reviewed request.";
        if (detail.work_thread?.review?.critic_needs_input) {
          get("status").textContent = "Critic needs input · Open its conversation below"; get("status").hidden = false;
        }
      }
    }
    decorate(body, key) {
      if (!this.settings.has(key) || body.message.trim().startsWith("/")) return;
      if (body.images?.length) throw new Error("Review supports text answers and plans. Remove images to enable it.");
      body.review = {...this.settings.get(key)};
      // Persist the exact submission key across transport retries and page reloads.
      const fingerprint = JSON.stringify([body.message, body.mentions, body.review]);
      const storageKey = "review-request:" + key;
      let prior = this.requests.get(key);
      try { prior ||= JSON.parse(sessionStorage.getItem(storageKey)); } catch { /* Memory is sufficient within this page. */ }
      if (prior?.fingerprint !== fingerprint) prior = {fingerprint, id: crypto.randomUUID()};
      this.requests.set(key, prior); body.requestId = prior.id;
      try { sessionStorage.setItem(storageKey, JSON.stringify(prior)); } catch { /* Keep memory fallback. */ }
    }
    sent(key) {
      this.settings.delete(key); this.requests.delete(key);
      try { sessionStorage.removeItem("review-request:" + key); } catch { /* Storage may be unavailable. */ }
    }
    async configure() {
      const key = this.key, detail = this.detail, dialog = this.dialog;
      const saved = this.settings.get(key);
      const node = (tag, text, cls) => element(this.document, tag, text, cls);
      const form = node("form"), body = node("div", "", "review-body");
      const title = node("h2", "Review this request");
      title.tabIndex = -1;
      title.autofocus = true;
      const summary = node("p", "", "review-summary");
      summary.append(node("strong", saved ? "On for the next eligible request only." : "Next eligible request only."),
        " A dedicated critic checks the text answer or plan before delivery.");
      const fields = node("div", "", "review-fields"), critic = node("div", "", "review-critic");
      body.append(title, summary, fields);
      form.append(body);
      dialog.replaceChildren(form);
      dialog.onclose = () => {
        if (!dialog.open) this.document.getElementById("composer-more")?.focus?.();
      };
      const field = (group, label, tag) => {
        const wrapper = node("label", label), input = node(tag);
        wrapper.append(input); group.append(wrapper); return input;
      };
      const option = (value, text) => { const item = node("option", text); item.value = value; return item; };
      const instructions = field(fields, "Review standard", "textarea");
      instructions.required = true;
      instructions.maxLength = 4000;
      instructions.value = saved?.standard ?? standard;
      const validation = node("p", "", "review-error");
      validation.id = "review-validation";
      validation.setAttribute("role", "alert");
      instructions.setAttribute("aria-describedby", validation.id);
      instructions.parentElement.append(validation);
      fields.append(critic);
      const client = field(critic, "Critic provider", "select");
      for (const [value, label] of [["codex", "Codex"], ["claude", "Claude Code"], ["antigravity", "Antigravity"], ["kimi", "Kimi Code"], ["muse", "Muse Code"]]) client.append(option(value, label));
      client.value = saved?.client || detail.session?.client || detail.work_thread.client || "codex";
      const model = field(critic, "Critic model", "select");
      const error = node("p", "", "review-error"), retry = node("button", "Retry");
      error.id = "review-catalog-error";
      error.setAttribute("role", "alert");
      model.setAttribute("aria-describedby", error.id);
      retry.type = "button";
      const recovery = node("div", "", "review-recovery");
      recovery.append(error, retry);
      critic.append(recovery);
      const effort = field(critic, "Reasoning", "select");
      const notes = node("dl");
      for (const [term, description] of [
        ["Limits", "One revision and recheck within four turns and ten minutes. Tools can still run."],
        ["Shared with critic", "Your original request, earlier user messages and repository instructions."],
        ["Findings", "The critic separates checks, inferences and unverified claims. Agreement isn’t proof."],
      ]) notes.append(node("dt", term), node("dd", description));
      body.append(notes);
      const controls = node("div", "", "review-controls");
      form.append(controls);
      if (saved) {
        const off = node("button", "Turn off", "quiet");
        off.type = "button";
        off.onclick = () => { this.sent(key); dialog.close(); this.changed(); };
        controls.append(off);
      }
      const cancel = node("button", "Cancel"), save = node("button", saved ? "Save changes" : "Enable review", "primary");
      cancel.type = "button"; save.type = "submit";
      cancel.onclick = () => dialog.close();
      controls.append(cancel, save);

      let models = [], flight = 0, provider;
      const selected = () => provider === client.value ? models.find(item => item.model === model.value) : null;
      const validate = () => {
        const choice = selected();
        const valid = instructions.value.trim().length > 0 && instructions.value.length <= instructions.maxLength;
        validation.textContent = valid ? "" : "Enter a review standard of up to 4,000 characters.";
        save.disabled = !valid || !choice || (effort.value !== "" &&
          !choice.supportedReasoningEfforts?.some(item => item.reasoningEffort === effort.value));
      };
      const efforts = () => {
        const choice = selected();
        effort.disabled = !choice;
        effort.replaceChildren(option("", choice ? "Model default" : "—"));
        for (const {reasoningEffort: value} of choice?.supportedReasoningEfforts || []) {
          effort.append(option(value, value.charAt(0).toUpperCase() + value.slice(1)));
        }
        effort.value = saved?.client === provider && saved.effort && [...effort.options].some(o => o.value === saved.effort) ? saved.effort : "";
        validate();
      };
      const showFailure = (message, reason) => {
        recovery.hidden = false;
        error.textContent = message;
        if (!reason?.alertRecorded) this.reportError?.({
          message: "Review (" + provider + "): " + message,
          status: reason?.status, path: "models?client=" + provider,
        });
      };
      const load = async () => {
        const current = ++flight;
        provider = client.value;
        const active = () => current === flight && dialog.open && dialog.contains(form) && client.value === provider;
        models = [];
        model.disabled = true;
        model.replaceChildren(option("", "Loading…"));
        model.value = "";
        efforts();
        error.textContent = "";
        recovery.hidden = true;
        let data, failure;
        try {
          data = await this.api("models?client=" + encodeURIComponent(provider));
        } catch (reason) { failure = reason; }
        if (!active()) return;
        models = Array.isArray(data?.data) ? data.data.filter(item => item?.model) : [];
        if (!models.length) {
          model.replaceChildren(option("", "Unavailable"));
          showFailure(failure ? "Could not load models." : "No models available.", failure);
          return;
        }
        const preferred = saved?.client === provider ? saved.model : provider === detail.session?.client ? detail.session.model : null;
        const available = models.some(item => item.model === preferred);
        const missing = saved?.client === provider && saved.model && !available;
        model.replaceChildren(...models.map(item => option(item.model, item.displayName || item.model)));
        if (missing) {
          const placeholder = option("", "Choose a model");
          placeholder.disabled = true;
          model.prepend(placeholder);
          showFailure("Saved model unavailable. Choose another model.");
        }
        model.value = available ? preferred : missing ? "" : models[0].model;
        model.disabled = false;
        efforts();
      };
      retry.onclick = () => { client.focus?.(); return load(); };
      client.onchange = load;
      model.onchange = () => {
        if (selected()) {
          error.textContent = "";
          recovery.hidden = true;
        }
        efforts();
      };
      effort.onchange = instructions.oninput = validate;
      form.onsubmit = event => {
        event.preventDefault();
        validate();
        if (save.disabled) return;
        this.settings.set(key, {client: client.value, model: model.value, effort: effort.value || null, standard: instructions.value});
        dialog.close(); this.changed();
      };
      dialog.showModal();
      await load();
    }
    static turns(turns, runs, threadId) {
      if (!runs.length) return turns;
      const hidden = new Set(runs.flatMap(r => r.steps.filter(s => s.actor_id === threadId).map(s => s.turn_id)).filter(Boolean));
      const receipts = new Set(runs.map(r => "review:" + r.id));
      const output = turns.filter(t => !receipts.has(t.id)).map(t => hidden.has(t.id) || t.items?.some(i => i.type === "reviewStage")
        ? {...t, items: t.items.filter(i => !["userMessage", "agentMessage", "reasoning", "reviewStage"].includes(i.type))} : t);
      for (const run of runs) {
        const first = run.steps.find(s => s.actor_id === threadId && s.turn_id);
        const original = turns.find(t => t.id === first?.turn_id);
        output.push({id: "review:" + run.id, startedAt: original?.startedAt || run.created_at,
          items: [{type: "reviewReceipt", review: run}], status: run.active ? "inProgress" : "completed"});
      }
      const stamp = t => typeof t.startedAt === "number" ? t.startedAt : Date.parse(t.startedAt || t.started_at) / 1000;
      return output.sort((a, b) => (stamp(a) || 0) - (stamp(b) || 0));
    }
    static card(document, run, {render, open, expanded}) {
      const node = (tag, text, cls) => element(document, tag, text, cls);
      const card = node("article", "", "review-card");
      const label = run.active ? phases[run.phase] : ({complete: "Review complete", incomplete: "Review incomplete", cancelled: "Review stopped", superseded: "Review replaced"}[run.state] || run.state);
      card.append(node("p", run.packet.original_request, "review-request"), node("strong", label));
      const summary = run.steps.find(s => s.stage === "recheck")?.result || run.steps.find(s => s.stage === "review")?.result;
      if (run.active) card.append(node("p", "Draft → Review → Revision → Recheck · At most four turns / ten minutes", "muted"));
      if (run.error) card.append(node("p", run.error));
      if (run.state === "complete") {
        const unresolved = summary?.findings?.length || summary?.rechecks?.some(f => f.status !== "resolved");
        card.append(node("p", !unresolved ? "No material findings remain according to the critic. Review is not independent verification." : "Review budget complete. Material findings or disagreements remain; inspect them below."));
        const answer = node("div", "", "markdown"); answer.innerHTML = render(run.draft || ""); card.append(answer);
      }
      const details = node("details"); details.dataset.id = "review:" + run.id; details.open = !!expanded;
      details.append(node("summary", "Inspect draft, feedback and evidence")); card.append(details);
      details.append(node("p", "Review standard: " + run.standard));
      if (run.critic_id) {
        const link = node("button", "Open critic conversation", "quiet"); link.type = "button"; link.onclick = () => open(run.critic_id); details.append(link);
      }
      for (const step of run.steps) {
        if (!step.result) continue;
        const report = node("section"); report.append(node("h3", phases[step.stage]));
        if (step.result.draft) {
          const draft = node("details"); draft.append(node("summary", "Draft · " + (step.stage === "draft" ? "1" : "2") + (run.active || run.state !== "complete" ? " · Provisional" : "")));
          const text = node("div", "", "markdown"); text.innerHTML = render(step.result.draft); draft.append(text); report.append(draft);
        }
        if (step.result.coverage) report.append(node("p", "Coverage: " + step.result.coverage));
        for (const finding of step.result.findings || []) report.append(node("p", finding.id + " · " + finding.verification + ": " + finding.issue + "\nEvidence: " + finding.evidence + "\nAction: " + finding.action, "review-finding"));
        for (const item of step.result.dispositions || step.result.rechecks || []) report.append(node("p", item.id + " · " + (item.decision || item.status) + ": " + item.reason));
        details.append(report);
      }
      return card;
    }
  }
  if (typeof module !== "undefined") module.exports = {ReviewUI, standard};
  globalThis.ReviewUI = ReviewUI;
})();
