/* Shared backend search; the browser owns presentation and stale-response guards. */
(function (root) {
  "use strict";
  const LIST_PAGES = 5;
  function parameters(query, scope, mine, filters) {
    const params = new URLSearchParams({q: query.trim(), scope, my_messages: String(mine)});
    // The server prefers the Project identity and still accepts a directory.
    if (scope !== "all_projects") for (const key of ["workspace_project_id", "project_cwd"]) {
      if (Object.hasOwn(filters, key)) params.set(key, filters[key]);
    }
    if (scope === "current") for (const key of ["show", "phase", "repository", "project"]) {
      if (filters[key]) params.set(key, filters[key]);
    }
    return params.toString();
  }
  function highlight(document, element, text, query) {
    const terms = [...new Set(query.trim().split(/\s+/).filter(Boolean))];
    const pattern = new RegExp("(" + terms.map(t => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|") + ")", "gi");
    for (const part of String(text).split(pattern)) {
      const matched = terms.some(t => t.toLocaleLowerCase() === part.toLocaleLowerCase());
      const child = matched ? document.createElement("mark") : document.createTextNode(part);
      if (matched) child.textContent = part;
      element.append(child);
    }
  }
  function listCoverage(coverage) {
    const {threads, saved_histories: saved, partial_histories: partial, missing_histories: missing} = coverage || {};
    const known = n => Number.isSafeInteger(n) && n >= 0;
    const valid = n => known(n) && (!known(threads) || n <= threads);
    // A live turn can count as both saved and partial. Missing histories overlap neither.
    const uncertain = !known(threads) || ![saved, partial, missing].every(valid) ||
      saved + partial + missing < threads || Math.max(saved, partial) + missing > threads;
    const parts = [];
    if (!uncertain && saved) parts.push("Saved messages included");
    if (valid(partial) && partial) parts.push(partial + (partial === 1 ? " partial history" : " partial histories"));
    if (valid(missing) && missing) parts.push(missing + " without searchable messages");
    if (uncertain) parts.push("History coverage uncertain");
    const scope = threads + (threads === 1 ? " thread" : " threads");
    const limited = uncertain || partial > 0 || missing > 0;
    return {
      text: [known(threads) && scope + " in scope", ...parts].filter(Boolean).join(" · "),
      compact: !limited && saved ? "Searched " + scope + " & saved messages" : "",
      includesSaved: !uncertain && saved > 0,
      limited,
    };
  }
  class Search {
    constructor({document, api, filters, presentation = () => "results", onMatches = () => {}}) {
      Object.assign(this, {document, api, filters, presentation, onMatches});
      this.$ = id => document.getElementById(id);
      this.serial = 0; this.signature = ""; this.items = []; this.matched = null;
      this.$("search-scope").onchange = this.$("search-mine").onchange = () => this.update();
      this.$("search-more").onclick = () => {
        if (!this.pending && this.cursor) return this.fetch(this.signature, this.serial, this.cursor);
      };
      this.$("search-retry").onclick = () => {
        if (this.pending) return;
        this.signature = "";
        this.update();
      };
    }
    node(tag, text, className) {
      const el = this.document.createElement(tag);
      if (text != null) el.textContent = text;
      if (className) el.className = className;
      return el;
    }
    /*
     * Returns true when the search results replace the overview. The List
     * overview keeps its rows and filters them instead: it asks the backend
     * which threads in the current view have matching saved messages, then
     * reads them through `matches()`.
     */
    update() {
      const query = this.$("search").value.trim(), active = !!query;
      const list = active && this.presentation() === "list";
      this.$("search-options").hidden = !active || list;
      this.$("conversation-results").hidden = !active || list;
      this.$("overview").hidden = active && !list;
      if (!list) this.listResult = null;
      if (!active) {
        clearTimeout(this.timer); this.serial++; this.signature = ""; this.matched = null;
        return false;
      }
      if (list) {
        const signature = "list:" + parameters(query, "current", false, this.filters());
        if (signature === this.signature) return false;
        clearTimeout(this.timer);
        const serial = ++this.serial;
        this.signature = signature; this.query = query; this.items = []; this.matched = null;
        this.listResult = {query, serial, status: "pending", items: new Map(), pages: 0};
        this.timer = setTimeout(() => this.collect(signature.slice(5), serial), 200);
        return false;
      }
      const signature = parameters(query, this.$("search-scope").value, this.$("search-mine").checked, this.filters());
      if (signature === this.signature) return true;
      this.matched = null;
      clearTimeout(this.timer);
      const serial = ++this.serial;
      this.signature = signature; this.query = query; this.items = []; this.cursor = null;
      this.$("search-hits").replaceChildren();
      this.pending = true;
      this.$("search-more").hidden = true;
      const retry = this.$("search-retry");
      retry.hidden = this.document.activeElement !== retry;
      retry.ariaDisabled = "true";
      this.$("search-total").textContent = "";
      this.$("search-scope-count").textContent = "";
      this.$("search-saved-count").textContent = "";
      this.$("search-limitations").textContent = "";
      this.$("search-page-status").textContent = "";
      this.$("search-status").textContent = "Searching saved conversations…";
      this.$("results-count").textContent = "";
      this.timer = setTimeout(() => this.fetch(signature, serial), 200);
      return true;
    }
    /** Thread IDs whose saved messages or thread information match the List query, once known. */
    matches() {
      return this.matched;
    }
    retryList() {
      if (this.listResult?.status !== "failed") return;
      this.listResult.status = "pending";
      this.listResult.retrying = true;
      this.matched = null;
      this.onMatches();
      return this.collect(this.signature.slice(5), this.serial);
    }
    async collect(signature, serial) {
      const list = this.listResult;
      try {
        // Resume a failed page without dropping earlier matches or extending the page budget.
        while (list.pages < LIST_PAGES) {
          const result = await this.api("search?" + signature + (list.cursor ? "&cursor=" + encodeURIComponent(list.cursor) : ""));
          if (serial !== this.serial) return;
          for (const item of result.items) {
            if (item?.thread_id && !list.items.has(item.thread_id)) list.items.set(item.thread_id, item);
          }
          list.pages++;
          list.cursor = result.next_cursor;
          const coverage = listCoverage(result.coverage);
          if (list.coverage && list.coverage !== coverage.text) list.coverageChanged = true;
          list.coverage = coverage.text;
          list.compactCoverage = coverage.compact;
          list.includesSaved = coverage.includesSaved;
          list.limited = coverage.limited || !!list.coverageChanged;
          if (!list.cursor) break;
        }
        list.status = list.cursor ? "truncated" : list.limited ? "limited" : "ready";
      } catch {
        if (serial !== this.serial) return;
        list.status = "failed";
      }
      this.matched = new Set(list.items.keys());
      this.onMatches();
    }
    async fetch(signature, serial, cursor = null) {
      const more = this.$("search-more"), retry = this.$("search-retry");
      this.pending = true;
      more.ariaDisabled = retry.ariaDisabled = "true";
      if (cursor) {
        this.$("search-page-status").textContent = "";
        more.textContent = "Loading more conversations…";
      }
      try {
        const page = await this.api("search?" + signature + (cursor ? "&cursor=" + encodeURIComponent(cursor) : ""));
        if (serial !== this.serial) return;
        // Pages are live; a thread moving in rank should not appear twice.
        const known = new Set(this.items.map(item => item.thread_id));
        const offset = this.items.length;
        const additions = page.items.filter(item => {
          if (known.has(item.thread_id)) return false;
          known.add(item.thread_id);
          return true;
        });
        this.items.push(...additions);
        this.cursor = page.next_cursor;
        this.render(page.coverage, additions);
        more.textContent = "More conversations";
        // Keep existing links mounted. Only advance a reader still on the paging control.
        if (cursor && this.document.activeElement === more) {
          const first = this.$("search-hits").children[offset];
          const target = first?.querySelector("a") || (this.cursor ? more : retry);
          target.focus({preventScroll: true});
          target.scrollIntoView({block: "center"});
        }
        more.hidden = !this.cursor;
      } catch (error) {
        if (serial !== this.serial) return;
        const message = error.message || "Search failed. Try again.";
        if (cursor) {
          this.$("search-page-status").textContent = message;
          more.textContent = "Retry loading conversations";
        } else {
          this.$("search-status").textContent = message;
          retry.textContent = "Try again";
          retry.hidden = false;
        }
      } finally {
        if (serial === this.serial) {
          this.pending = false;
          more.ariaDisabled = retry.ariaDisabled = "false";
        }
      }
    }
    renderCoverage(coverage) {
      const scope = {all: "This project, including closed", all_projects: "All projects, including closed", current: "Current view"}[this.$("search-scope").value];
      const {threads, saved_histories: saved, partial_histories: partial, missing_histories: missing} = coverage || {};
      const known = value => Number.isSafeInteger(value) && value >= 0;
      const limits = [];
      if (known(partial) && partial) limits.push([partial, partial === 1 ? "partial history" : "partial histories"]);
      if (known(missing) && missing) limits.push([missing, "without searchable messages"]);
      // Live turns can contribute to both saved and partial counts. Never derive
      // missing histories by subtraction or treat the categories as exclusive.
      if (!known(threads) || ![saved, partial, missing].every(n => known(n) && n <= threads)
          || saved + partial + missing < threads) {
        limits.push([null, "History coverage uncertain"]);
      }
      // Coverage describes the entire scope, including conversations matching only by context.
      const count = this.$("search-scope-count");
      count.replaceChildren();
      if (known(threads)) {
        const noun = threads === 1 ? " conversation" : " conversations";
        count.append(String(threads), this.node("span", noun, "search-scope-noun"), " in scope");
      }
      this.$("search-saved-count").textContent = known(saved) && known(threads) && saved <= threads
        ? " · " + saved + " with saved history" : "";
      const notices = this.$("search-limitations");
      notices.replaceChildren();
      for (const [value, label] of limits) {
        if (notices.children.length) notices.append(this.node("span", " · ", "search-separator"));
        const notice = this.node("span");
        if (value !== null) notice.append(this.node("strong", value), " ");
        notice.append(label);
        notices.append(notice);
      }
      this.$("search-status").textContent = scope + ". Sessions outside Ribbon Field are not included.";
    }
    render(coverage, additions) {
      this.renderCoverage(coverage);
      const count = this.items.length;
      const total = count + (this.cursor ? "+" : "") + " matching conversation" + (count === 1 && !this.cursor ? "" : "s");
      this.$("results-count").textContent = total;
      this.$("search-total").textContent = count ? total : "No matching conversations";
      const area = this.$("search-hits");
      if (!count) {
        if (this.$("search-scope").value !== "all_projects") {
          const expand = this.node("button", "Search all projects", "primary"); expand.type = "button";
          expand.onclick = () => {
            const scope = this.$("search-scope");
            scope.value = "all_projects";
            scope.focus();
            this.update();
          };
          area.append(expand);
        }
        const terms = new Set(this.query.toLowerCase().split(/\s+/));
        const advice = this.$("search-mine").checked
          ? "Turn off My messages to include replies."
          : terms.size > 1 ? "Try fewer words." : "Try a different word.";
        area.append(this.node("p", advice, "search-guidance"));
      }
      for (const item of additions) {
        const card = this.node("article", null, "search-hit");
        const identity = this.node("header");
        const title = this.node("a", null, "search-title"); title.href = item.url;
        const name = this.node("span");
        highlight(this.document, name, item.title, this.query);
        const location = this.node("span", null, "search-meta");
        const folder = item.cwd?.split("/").filter(Boolean).pop();
        if (folder) location.append(this.node("strong", folder), " · ");
        const provider = {muse: "Muse Code", kimi: "Kimi", antigravity: "Antigravity", claude: "Claude"}[item.client] || "Codex";
        location.append([provider, {now: "Now", later: "Later", archived: "Closed"}[item.attention]].filter(Boolean).join(" · "));
        location.title = item.cwd || "";
        title.append(this.node("span", "Open conversation ", "sr-only"), name, location);
        const heading = this.node("h3"); heading.append(title); identity.append(heading);
        const messages = this.node("div", null, "search-messages");
        card.append(identity, messages);
        for (const match of item.matches) {
          const link = this.node("a", null, "search-excerpt"); link.href = match.url;
          const when = match.timestamp == null ? "Date unavailable" : new Date(match.timestamp * 1000).toLocaleString();
          const byline = this.node("span", null, "search-meta");
          const author = this.node("span");
          author.append(this.node("strong", match.role === "user" ? "You" : "Assistant"), " · " + when);
          byline.append(author, this.node("span", "Go to message", "search-jump"));
          link.append(byline);
          const excerpt = this.node("span"); highlight(this.document, excerpt, match.excerpt, this.query); link.append(excerpt);
          messages.append(link);
        }
        if (!item.matches.length) {
          const context = this.node("p", null, "search-context");
          const source = this.node("span", null, "search-meta");
          source.append(this.node("strong", "Conversation details"));
          context.append(source);
          highlight(this.document, context, item.summary || item.original_request, this.query);
          messages.append(context);
        } else if (item.context_match) {
          messages.append(this.node("small", "Also matches conversation details.", "search-meta"));
        }
        if (item.message_count > item.matches.length) {
          const total = item.message_count + (item.message_count === 1 ? " matching message" : " matching messages");
          const shown = item.matches.length ? " · showing the best " + item.matches.length : "";
          messages.append(this.node("small", total + shown, "search-meta"));
        }
        area.append(card);
      }
      this.$("search-retry").textContent = count ? "Refresh results" : "Refresh";
      this.$("search-retry").hidden = false;
    }
  }
  const exports = {Search, parameters, highlight};
  if (typeof module !== "undefined" && module.exports) module.exports = exports;
  else root.ConversationSearch = exports;
})(typeof globalThis !== "undefined" ? globalThis : this);
