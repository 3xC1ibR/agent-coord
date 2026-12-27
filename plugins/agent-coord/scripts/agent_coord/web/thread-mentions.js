"use strict";
(() => {
  class ThreadMentionDraft {
    constructor(text = "", refs = []) { this.text = text; this.refs = refs.map(r => ({...r})); this.validate(); }
    validate() { this.refs = this.refs.filter(r => Number.isInteger(r.start) && Number.isInteger(r.end) && r.start >= 0 && r.end > r.start && this.text.slice(r.start, r.end) === r.text); }
    edit(start, end, replacement) {
      const delta = replacement.length - (end - start);
      this.refs = this.refs.filter(r => !(start === end && start === r.end && (r.kind === "file" ? /^[\p{L}\p{N}_@./-]/u : /^[\p{L}\p{N}_@]/u).test(replacement)) && !(start < r.end && end > r.start) && !(start === end && start > r.start && start < r.end))
        .map(r => r.start >= end ? {...r, start:r.start + delta, end:r.end + delta} : r);
      this.text = this.text.slice(0, start) + replacement + this.text.slice(end); this.validate();
    }
    update(text, hint) {
      if (text === this.text) return;
      if (!hint) { this.text = text; this.refs = []; return; } // Unknown replacements never infer a binding from a name.
      const old = this.text;
      let prefix = 0, suffix = 0;
      const before = Math.min(hint.start, old.length), after = old.length - hint.end;
      if (hint.forward) {
        while (prefix < before && prefix < text.length && old[prefix] === text[prefix]) prefix++;
        while (suffix < after && suffix < text.length-prefix && old[old.length-1-suffix] === text[text.length-1-suffix]) suffix++;
      } else {
        while (suffix < after && suffix < text.length && old[old.length-1-suffix] === text[text.length-1-suffix]) suffix++;
        while (prefix < before && prefix < text.length-suffix && old[prefix] === text[prefix]) prefix++;
      }
      this.edit(prefix, old.length-suffix, text.slice(prefix,text.length-suffix));
    }
    select(start, end, thread) {
      const text = "@" + (thread.kind === "file" ? thread.path : (thread.title || "Untitled thread")).replace(/\s+/g, " ").trim();
      this.edit(start, end, text + " ");
      this.refs.push(thread.kind === "file" ? {start,end:start+text.length,text,kind:"file",root:thread.root,path:thread.path} : {start,end:start+text.length,text,session_id:thread.thread_id});
      this.refs.sort((a,b)=>a.start-b.start);
      return start+text.length+1;
    }
    snapshot() { this.validate(); return this.refs.map(r=>({...r})); }
  }
  class ThreadMentions {
    constructor({input, menu, references, getThread, loadThreads, loadFiles = null, getWorkspace = () => "", canComplete = () => true, onChange = () => {}}) {
      Object.assign(this,{input,menu,references,getThread,loadThreads,loadFiles,getWorkspace,canComplete,onChange});
      this.drafts=new Map(); this.matches=[]; this.index=0;
      this.conversation = menu.id === "thread-mentions";
      if (this.conversation) {
        const view = input.ownerDocument.defaultView;
        const fit = () => this.fitMenu();
        menu.addEventListener("scroll", () => this.updateScrollIndicator());
        view?.addEventListener("resize", fit);
        view?.visualViewport?.addEventListener("resize", fit);
        view?.visualViewport?.addEventListener("scroll", fit);
        if (view?.ResizeObserver) {
          const observer = new view.ResizeObserver(fit);
          observer.observe(menu);
          observer.observe(menu.parentElement);
          const conversation = menu.closest(".conversation");
          if (conversation) observer.observe(conversation);
        }
      }
      input.addEventListener("beforeinput", e=>{this.hint={start:input.selectionStart,end:input.selectionEnd,forward:e.inputType?.includes("Forward")};});
      input.addEventListener("input", e=>{
        this.draft().update(input.value,this.hint);this.hint=null;this.dismissed=null;
        if(e.isComposing)this.close();else this.render();this.onChange();
      });
      input.addEventListener("compositionstart",()=>{this.composing=true;this.close();});
      input.addEventListener("compositionend",()=>{this.composing=false;this.render();});
      input.addEventListener("focus",()=>{this.dismissed=null;this.catalog=null;this.render();});
      input.addEventListener("blur",()=>this.close());
      input.addEventListener("click",()=>this.render());
      input.addEventListener("keyup", event => {
        if (event.key === this.completionKey) this.completionKey = null;
        this.render();
      });
      menu.addEventListener("pointerdown",e=>e.preventDefault());
      menu.addEventListener("mousedown",e=>e.preventDefault());
    }
    draft(id=this.getThread()) { if(!this.drafts.has(id))this.drafts.set(id,new ThreadMentionDraft());return this.drafts.get(id); }
    snapshot(id=this.getThread(), text = id===this.getThread()?this.input.value:this.draft(id).text) {
      const draft=this.draft(id);draft.update(text);return draft.snapshot();
    }
    restore(id,text,refs=[]) {this.drafts.set(id,new ThreadMentionDraft(text,refs));if(id===this.getThread())this.render();}
    move(from,to) {this.drafts.set(to,this.draft(from));this.drafts.delete(from);}
    sent(id,text,refs) {
      const draft=this.draft(id);
      if(draft.text===text) {draft.text="";draft.refs=[];}
    }
    query() {
      const i=this.input;
      if(this.composing||!this.canComplete()||i.disabled||i.ownerDocument.activeElement!==i||i.selectionStart!==i.selectionEnd)return null;
      const caret=i.selectionStart;
      if(this.draft().refs.some(r=>caret>r.start&&caret<=r.end))return null;
      const match=/(?:^|[\s(\[{])@([^@\n]*)$/.exec(i.value.slice(0,caret));
      if(!match)return null;
      const start=caret-match[1].length-1;
      if(this.draft().refs.some(r=>r.start===start))return null;
      return {start,end:caret,prefix:match[1].toLowerCase()};
    }
    placement(item) {
      return item.attention === "archived" ? "Closed" : item.attention === "later" ? "Later" : "Now";
    }
    context(t) {return [t.client, this.placement(t),t.cwd,t.thread_id.slice(-8)].filter(Boolean).join(' · ');}
    draftKey() {
      return JSON.stringify([this.getThread(), this.input.value, this.input.selectionStart]);
    }
    close() {
      this.menu.hidden=true;
      if(this.input.getAttribute('aria-activedescendant')?.startsWith(this.menu.id+'-')) {this.input.setAttribute('aria-expanded','false');this.input.removeAttribute('aria-activedescendant');}
    }
    renderReferences(draft) {
      // A blur can render status between pointerdown and click. Keep the
      // actual button (and keyboard focus) while its binding is unchanged.
      if (this.boundDraft === draft && this.boundRefs.length === draft.refs.length &&
          draft.refs.every((ref, index) => ref === this.boundRefs[index])) return;
      this.boundDraft = draft;
      this.boundRefs = draft.refs.slice();
      this.references.replaceChildren();
      for(const ref of draft.refs) {
        const chip=this.input.ownerDocument.createElement('button');chip.type='button';chip.className='thread-reference';
        chip.textContent=ref.text+' · '+(ref.kind === 'file' ? 'File' : ref.session_id.slice(-8))+' ×';chip.setAttribute('aria-label','Remove reference '+ref.text+' '+(ref.path || ref.session_id));
        chip.onclick = () => {
          if (this.draft() !== draft || this.input.value !== draft.text || !draft.refs.includes(ref)) return;
          draft.edit(ref.start, ref.end, "");
          this.input.value = draft.text;
          this.input.focus();
          this.render();
          this.onChange();
        };
        this.references.append(chip);
      }
    }
    displayIdentifier(id) {
      // Keep the familiar suffix unless another visible identity shares it.
      const suffix = id.slice(-8);
      const collision = this.matches.some(item => item.thread_id !== id && item.thread_id?.endsWith(suffix));
      return collision ? id : suffix;
    }
    fileLocation(item) {
      const split = item.path.lastIndexOf("/") + 1;
      const name = item.path.slice(split);
      const root = item.root + (split && !item.root.endsWith("/") ? "/" : "");
      const directory = item.path.slice(0, split);
      // Compare only the six displayed files. Walk components from the end
      // once per peer, even for paths with a long common trailing directory.
      const location = root + directory;
      const parts = location.replace(/\/$/, "").split("/");
      let depth = 0;
      for (const peer of this.matches) {
        if (peer.kind !== "file" || peer === item) continue;
        const relative = peer.path.split("/");
        if (relative.pop() !== name) continue;
        const other = peer.root.replace(/\/$/, "").split("/").concat(relative);
        let shared = 0;
        while (shared < parts.length && parts.at(-shared - 1) === other.at(-shared - 1)) shared++;
        depth = Math.max(depth, shared + 1);
      }
      // Preserve separators and the original spelling, even for a file
      // directly in the workspace or a root with a trailing slash.
      const offset = depth ? parts.slice(0, -depth).reduce((n, part) => n + part.length + 1, 0) : location.length;
      return {name, root, directory, offset};
    }
    renderOption(option, item) {
      const doc = this.input.ownerDocument;
      const file = item.kind === "file";
      const title = file ? item.path : item.title || "Untitled thread";
      const field = (className, text, parent = option) => {
        const span = doc.createElement("span");
        span.className = className;
        span.textContent = text;
        parent.append(span);
        return span;
      };
      const icon = doc.createElementNS("http://www.w3.org/2000/svg", "svg");
      icon.setAttribute("aria-hidden", "true");
      icon.setAttribute("viewBox", "0 0 24 24");
      const path = doc.createElementNS(icon.namespaceURI, "path");
      path.setAttribute("d", file ? "M5 2h9l5 5v15H5z M14 2v6h5 M9 12h6m-6 4h6" :
        "M5 4h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2h-9l-6 4v-4a2 2 0 0 1-1-2V6a2 2 0 0 1 2-2Z");
      icon.append(path);
      option.append(icon);
      if (file) {
        const {name, root, directory, offset} = this.fileLocation(item);
        option.className = "mention-file";
        field("sr-only", "File · ");
        const detail = field("mention-detail", "");
        // Keep the relative path contiguous in reading order, including
        // when the distinguishing suffix extends into the workspace.
        const workspace = directory ? field("mention-root", "", detail) : detail;
        workspace.textContent = root.slice(0, offset);
        if (offset < root.length) field("mention-suffix", root.slice(offset), workspace);
        const start = Math.max(0, offset - root.length);
        if (start) detail.append(directory.slice(0, start));
        if (start < directory.length) field("mention-suffix", directory.slice(start), detail);
        field("mention-name", name);
        option.setAttribute("aria-label", "File " + title + " · " + item.root);
      } else {
        const placement = this.placement(item);
        const heading = field("mention-title", "");
        field("mention-name", title, heading);
        field("mention-placement", placement, heading);
        field("mention-detail", [item.cwd, item.client].filter(Boolean).join(" · "));
        field("mention-identifier", this.displayIdentifier(item.thread_id));
        option.setAttribute("aria-label", ["Thread " + title, placement, item.cwd, item.client, item.thread_id].filter(Boolean).join(" · "));
      }
    }
    updateScrollIndicator() {
      const menu = this.menu;
      if (menu.hidden || !menu.style) return;
      // Show the remaining range on platforms with overlay scrollbars.
      const range = menu.scrollHeight - menu.clientHeight;
      const overlay = menu.offsetWidth === menu.clientWidth + 2 * menu.clientLeft;
      menu.style.setProperty("--mention-thumb", range > 0 && overlay ? 100 * menu.clientHeight / menu.scrollHeight + "%" : "0%");
      menu.style.setProperty("--mention-position", range > 0 ? 100 * menu.scrollTop / range + "%" : "0%");
    }
    fitMenu() {
      const menu = this.menu;
      if (!this.conversation || menu.hidden || !menu.style) return;
      const viewport = menu.ownerDocument.defaultView.visualViewport;
      const conversation = menu.closest(".conversation");
      // Omit the shared prefix only when the footer already shows it in full.
      const workspace = conversation?.querySelector("#workspace");
      const shared = workspace?.clientWidth > 0 && workspace.scrollWidth <= workspace.clientWidth &&
        (!viewport || workspace.getBoundingClientRect().bottom <= viewport.offsetTop + viewport.height) &&
        this.matches.every(item => item.kind !== "file" || item.root === workspace.textContent);
      menu.toggleAttribute("data-shared-workspace", Boolean(shared));
      const boundary = Math.max(conversation?.getBoundingClientRect().top || 0, viewport?.offsetTop || 0);
      const bottom = menu.getBoundingClientRect().bottom;
      const header = conversation?.querySelector(".conversation-head")?.getBoundingClientRect().bottom;
      const scale = menu.currentCSSZoom || 1;
      const inset = menu.children[0].offsetTop;
      const firstHeight = (menu.children[0].offsetHeight + 2 * (inset + menu.clientTop)) * scale;
      const top = bottom - header >= firstHeight ? Math.max(boundary, header) : boundary;
      const room = Math.floor((bottom - top) / scale);
      menu.style.setProperty("--mention-room", room + "px");
      // Fit complete rows at the opening edge, allowing a single long
      // identity to use the entire available height.
      const limit = menu.clientHeight - inset;
      const rows = Array.from(menu.children);
      const cut = rows.find(row => row.offsetTop + row.offsetHeight > limit);
      if (cut && cut !== rows[0] && rows.every(row => row.offsetHeight <= cut.offsetTop - inset)) {
        menu.style.setProperty("--mention-room", (cut.offsetTop + inset + 2 * menu.clientTop) + "px");
      }
      this.reveal();
      this.updateScrollIndicator();
    }
    reveal() {
      const menu = this.menu, option = menu.children[this.index];
      if (!option?.getBoundingClientRect) return !this.conversation;
      if (!menu.clientHeight) return false;
      const bounds = option.getBoundingClientRect();
      const scale = menu.currentCSSZoom || 1;
      const start = (bounds.top - menu.getBoundingClientRect().top) / scale - menu.clientTop;
      const end = start + bounds.height / scale - menu.clientHeight;
      if (bounds.height / scale > menu.clientHeight) {
        if (start <= 1 && end >= -1) return true;
        menu.scrollTop += start;
      } else if (start < -1) menu.scrollTop += Math.floor(start);
      else if (end > 1) menu.scrollTop += Math.ceil(end);
      else return true;
      return false;
    }
    render() {
      const draft=this.draft();draft.update(this.input.value);
      this.renderReferences(draft);
      const query=this.query(),key=this.draftKey();
      if(!query||key===this.dismissed){this.close();return;}
      if(!this.catalog) {
        if(!this.loading) {
          this.loading=true;
          Promise.resolve().then(()=>this.loadThreads()).then(threads=>{this.catalog=threads;this.loading=false;this.render();},()=>{this.loading=false;this.close();});
        }
        this.close();return;
      }
      const fileKey=JSON.stringify([this.getWorkspace(),query.prefix]);
      if(this.loadFiles && this.fileRequest?.key!==fileKey) {
        this.files=[];clearTimeout(this.fileTimer);
        const request = this.fileRequest = {key: fileKey};
        this.fileTimer=setTimeout(()=>{
          Promise.resolve().then(()=>this.loadFiles(query.prefix)).then(files=>{
            if(this.fileRequest===request){this.files=files;this.render();}
          },()=>{if(this.fileRequest===request){this.files=[];this.render();}});
        },120);
      }
      const matches=this.catalog.filter(t=>(t.title||'Untitled thread').toLowerCase().includes(query.prefix)).slice(0,this.files?.length ? 6 : 12).concat((this.files||[]).slice(0,6));
      if (!matches.length) { this.close(); return; }
      if (!this.menu.hidden && this.key === key && matches.length === this.matches.length &&
          matches.every((item, index) => item === this.matches[index])) return;
      const previous = this.key === key && !this.menu.hidden && this.matches[this.index];
      const position = previous ? matches.findIndex(item => previous.kind === "file" ?
        item.kind === "file" && item.root === previous.root && item.path === previous.path :
        item.thread_id === previous.thread_id) : -1;
      // Late file results reduce the thread quota. Never silently accept a
      // replacement if the selected thread fell outside the new result set.
      this.selectionChanged = Boolean(previous && position < 0);
      this.index = Math.max(0, position);
      this.key = key;
      this.matches = matches;
      this.menu.replaceChildren();this.menu.hidden=false;
      this.input.setAttribute('aria-controls',this.menu.id);this.input.setAttribute('aria-expanded','true');
      this.input.setAttribute('aria-activedescendant',this.menu.id+'-'+this.index);
      this.matches.forEach((thread,index)=>{
        const option=this.input.ownerDocument.createElement('button');option.type='button';option.id=this.menu.id+'-'+index;
        option.setAttribute('role','option');option.setAttribute('aria-selected',String(index===this.index));option.tabIndex=-1;
        if (this.conversation) this.renderOption(option, thread);
        else {
          const name=this.input.ownerDocument.createElement('span');name.textContent=(thread.kind === 'file' ? '▤ ' + thread.path : '↗ ' + (thread.title||'Untitled thread'));
          const context=this.input.ownerDocument.createElement('small');context.textContent=thread.kind === 'file' ? 'File · ' + thread.root : 'Thread · ' + this.context(thread);option.append(name,context);
        }
        option.onclick = () => {
          if (!this.menu.hidden && this.menu.children[index] === option) this.choose(thread);
        };
        this.menu.append(option);
      });
      this.fitMenu();
    }
    choose(thread) {
      const query=this.query();if(!query || this.key !== this.draftKey())return;
      const draft=this.draft(),caret=draft.select(query.start,query.end,thread);
      this.input.value=draft.text;this.input.focus();this.input.setSelectionRange(caret,caret);
      this.dismissed=this.draftKey();this.close();this.render();this.onChange();
    }
    keydown(event) {
      if (this.composing || event.isComposing || event.keyCode === 229) return false;
      const accept = event.key === "Enter" || event.key === "Tab";
      if (accept && event.repeat && this.completionKey === event.key) {
        event.preventDefault();
        return true;
      }
      if (event.key === "Escape" && this.query() && this.dismissed !== this.draftKey()) {
        event.preventDefault();
        this.dismissed = this.draftKey();
        this.close();
        return true;
      }
      if (this.menu.hidden) return false;
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        this.menu.children[this.index].setAttribute("aria-selected", "false");
        this.index = (this.index + (event.key === "ArrowDown" ? 1 : -1) + this.matches.length) % this.matches.length;
        const option = this.menu.children[this.index];
        option.setAttribute("aria-selected", "true");
        this.input.setAttribute("aria-activedescendant", option.id);
        this.selectionChanged = false;
        this.reveal();
        return true;
      }
      if (accept) {
        event.preventDefault();
        this.completionKey = event.key;
        if (event.repeat) return true;
        const visible = this.reveal();
        if (visible && !this.selectionChanged) this.choose(this.matches[this.index]);
        this.selectionChanged = false;
        return true;
      }
      return false;
    }
  }
  function displayMessage(text) {
    const markers = ["Selected thread references", "Selected workspace and thread references"].map(label=>"\n\n["+label+"; positions are UTF-16 offsets in the user text above]\n");
    const marker = markers.find(value=>text.includes(value)) || markers[0];
    const index = text.lastIndexOf(marker);
    if (index < 0) return {text, refs: []};
    const original = text.slice(0, index);
    try {
      const refs = JSON.parse(text.slice(index + marker.length));
      let end = 0;
      if (!Array.isArray(refs) || !refs.length || refs.length > 50 || !refs.every(ref => {
        const valid = ref && Number.isInteger(ref.start) && Number.isInteger(ref.end) && ref.start >= end && ref.end > ref.start &&
          ref.end <= original.length && (ref.kind === "file" ? typeof ref.root === "string" && typeof ref.path === "string" && ref.path.length > 0 : typeof ref.session_id === "string" && ref.session_id.length > 0) &&
          typeof ref.text === "string" && ref.text.startsWith("@") && original.slice(ref.start, ref.end) === ref.text;
        end = ref?.end; return valid;
      })) return {text, refs: []};
      return {text: original, refs};
    } catch { return {text, refs: []}; }
  }
  ThreadMentions.displayMessage = displayMessage;
  if(typeof module==='object'&&module.exports)module.exports={ThreadMentionDraft,ThreadMentions,displayMessage};
  else Object.assign(globalThis,{ThreadMentionDraft,ThreadMentions});
})();
