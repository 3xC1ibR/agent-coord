"use strict";
(() => {
  const MAX_IMAGES = 4, MAX_BYTES = 5 * 1024 * 1024;
  const TYPES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);
  const EXTENSIONS = {png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", webp: "image/webp", gif: "image/gif"};
  const isImageURL = url => typeof url === "string" && /^data:image\/(png|jpeg|webp|gif);base64,[A-Za-z0-9+/]+=*$/.test(url);
  // Conversation reads address saved images by digest instead of embedding them.
  const isImageReference = url => typeof url === "string" &&
    /^\/api\/browser\/conversations\/[^/?#]+\/turns\/[^/?#]+\/images\/[0-9a-f]{64}$/.test(url);

  // Center a long caption on the first difference from its closest sibling.
  function reviewName(name, items) {
    const letters = Array.from(name);
    const limit = 32;
    if (letters.length <= limit) return name;
    let difference = 0;
    for (const other of items) {
      if (other.name === name) continue;
      const sibling = Array.from(other.name);
      let index = 0;
      while (index < letters.length && letters[index] === sibling[index]) index++;
      difference = Math.max(difference, index);
    }
    if (!difference) return letters.slice(0, 12).join("") + "…" + letters.slice(-11).join("");
    const start = Math.max(0, Math.min(difference - 6, letters.length - limit));
    return (start ? "…" : "") + letters.slice(start, start + limit).join("") +
      (start + limit < letters.length ? "…" : "");
  }

  // Enter normally clicks on keydown. Commit both keys on release so a
  // held key cannot follow focus or activate a row scrolled out of view.
  function guardRemoval(document, area, button) {
    const visible = () => {
      const bounds = area.getBoundingClientRect(), rect = button.getBoundingClientRect();
      if (area.id === "image-attachments") {
        // A sliver of the target can remain visible after manual scrolling.
        const x = (rect.left + rect.right) / 2, y = (rect.top + rect.bottom) / 2;
        return document.activeElement === button &&
          x >= bounds.left && x < bounds.right && y >= bounds.top && y < bounds.bottom &&
          button.contains(document.elementFromPoint(x, y));
      }
      return rect.top < bounds.bottom && rect.bottom > bounds.top &&
        rect.left < bounds.right && rect.right > bounds.left;
    };
    let pressed = null;
    button.onblur = () => { pressed = null; };
    button.onkeydown = event => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      if (!event.repeat) pressed = visible() ? event.key : null;
      else if (!visible()) pressed = null;
    };
    button.onkeyup = event => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      const activate = pressed === event.key && visible();
      pressed = null;
      if (activate) button.click();
    };
  }

  class ChatImageAttachments {
    constructor({document, getThread, canAttach, onChange, onError, readFile}) {
      Object.assign(this, {document, getThread, canAttach, onChange, onError});
      this.drafts = new Map();
      // Composers that accept images: the primary conversation and each split pane.
      this.surfaces = new Set();
      this.renderedAreas = new WeakMap();
      this.readFile = readFile || (file => new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = reader.onabort = () => reject(new Error("Could not read " + file.name + ". Try attaching it again."));
        reader.readAsDataURL(file);
      }));
    }

    changed() {
      this.onChange?.();
      for (const surface of this.surfaces) surface.onChange?.();
    }

    items(id = this.getThread()) { return this.drafts.get(id) || []; }
    pending(id = this.getThread()) { return this.items(id).some(item => !item.url); }
    snapshot(id = this.getThread()) { return this.items(id).filter(item => item.url); }
    remove(id, item) {
      // A first send may have moved this draft while a later image was reading.
      if (!this.items(id).includes(item)) id = [...this.drafts].find(([, items]) => items.includes(item))?.[0];
      if (id === undefined) return;
      const remaining = this.items(id).filter(other => other !== item);
      if (remaining.length) this.drafts.set(id, remaining);
      else this.drafts.delete(id);
      this.changed();
    }
    move(from, to) {
      if (this.drafts.has(from)) this.drafts.set(to, this.drafts.get(from));
      this.drafts.delete(from);
    }
    sent(id, items) {
      // Preserve images added while a request was in flight, even in another thread.
      const remaining = this.items(id).filter(item => !items.includes(item));
      if (remaining.length) this.drafts.set(id, remaining);
      else this.drafts.delete(id);
      this.changed();
    }

    // A failed send returns its images ahead of any attached meanwhile.
    restore(id, items) {
      const restored = [...items, ...this.items(id).filter(item => !items.includes(item))].slice(0, MAX_IMAGES);
      if (restored.length) this.drafts.set(id, restored);
      else this.drafts.delete(id);
      this.changed();
    }

    async add(files, id = this.getThread(), canAttach = () => this.canAttach()) {
      if (!id || !canAttach()) return;
      const reads = [], errors = [];
      for (const file of Array.from(files)) {
        const mime = file.type || EXTENSIONS[file.name.split(".").pop().toLowerCase()];
        if (!TYPES.has(mime)) { errors.push(file.name + ": choose a PNG, JPEG, WebP, or GIF image."); continue; }
        if (!file.size || file.size > MAX_BYTES) { errors.push(file.name + ": images must be nonempty and at most 5 MiB."); continue; }
        const items = this.items(id);
        if (items.length >= MAX_IMAGES) { errors.push("Attach at most 4 images per message."); break; }
        // Browsers can name a dragged data-URL image after its entire payload.
        const name = file.name && file.name.length <= 255 ? file.name : "Image." + mime.split("/")[1];
        const item = {name, url: null};
        this.drafts.set(id, [...items, item]);
        reads.push(Promise.resolve().then(() => this.readFile(file)).then(result => {
          const encoded = String(result).split(",")[1] || "";
          const url = "data:" + mime + ";base64," + encoded;
          if (!isImageURL(url)) throw new Error("Could not read " + item.name + ". Try attaching it again.");
          item.url = url;
        }).catch(error => {
          this.remove(id, item);
          this.onError(error);
        }).finally(() => this.changed()));
      }
      this.changed();
      if (errors.length) this.onError(new Error([...new Set(errors)].join("\n")));
      await Promise.all(reads);
    }

    render() {
      const enabled = this.canAttach();
      this.document.getElementById("attach-image").disabled = !enabled;
      if (!enabled) this.highlight(false);
      this.renderArea(this.document.getElementById("image-attachments"), this.getThread(), enabled);
    }

    // Keep each button and decoded image across unrelated read completions.
    renderArea(area, id, enabled) {
      const items = this.items(id), previous = this.renderedAreas.get(area);
      const prior = previous?.id === id ? previous.rows : [];
      const sameOrder = prior.length === items.length && prior.every((row, i) => row.item === items[i]);
      if (sameOrder && previous?.id === id && previous.enabled === enabled &&
          prior.every(row => row.url === row.item.url)) return false;

      const focused = prior.findIndex(row => row.remove === this.document.activeElement);
      const rows = items.map(item => {
        const row = prior.find(entry => entry.item === item) || this.createRow(area, id, item);
        if (row.url !== item.url) {
          const image = this.document.createElement("img");
          image.src = item.url;
          image.alt = item.name;
          row.card.replaceChildren(image, row.caption, row.remove);
          row.url = item.url;
        }
        if (!sameOrder) row.caption.textContent = reviewName(item.name, items);
        row.remove.disabled = !enabled;
        return row;
      });
      this.renderedAreas.set(area, {id, enabled, rows});
      area.hidden = !items.length;
      if (!sameOrder || previous?.id !== id) area.replaceChildren(...rows.map(row => row.card));
      if (enabled && focused >= 0) {
        const target = rows.find(row => row === prior[focused]) || rows[Math.min(focused, rows.length - 1)];
        const control = target ? target.remove : area.parentElement.querySelector("textarea");
        if (control !== this.document.activeElement) control?.focus();
      }
      return true;
    }

    createRow(area, id, item) {
      const card = this.document.createElement("div");
      card.className = "image-attachment";
      const loading = this.document.createElement("span");
      loading.textContent = "Reading…";
      const caption = this.document.createElement("span");
      caption.title = item.name;
      const remove = this.document.createElement("button");
      remove.type = "button";
      remove.textContent = "×";
      remove.setAttribute("aria-label", "Remove " + item.name);
      remove.onclick = () => { if (!remove.disabled) this.remove(id, item); };
      guardRemoval(this.document, area, remove);
      card.append(loading, caption, remove);
      return {item, card, caption, remove, url: null};
    }

    highlight(active) {
      this.document.getElementById("conversation").classList.toggle("image-drag-over", active);
      this.document.getElementById("image-drop-hint").hidden = !active;
    }

    bind() {
      const doc = this.document;
      return this.bindSurface({
        zone: doc.getElementById("conversation"),
        picker: doc.getElementById("image-picker"),
        button: doc.getElementById("attach-image"),
        input: doc.getElementById("message"),
        getThread: () => this.getThread(),
        canAttach: () => this.canAttach(),
        highlight: active => this.highlight(active),
      });
    }

    // Connects one composer's attach button, file picker, clipboard and drop
    // zone; returns a function that disconnects its drop zone.
    bindSurface(surface) {
      const {picker, button, input} = surface;
      let pickerThread = null;
      if (button && picker) button.onclick = () => {
        if (!surface.canAttach()) return;
        pickerThread = surface.getThread();
        picker.value = "";
        picker.click();
      };
      if (picker) picker.onchange = () => {
        const files = Array.from(picker.files || []);
        picker.value = ""; // Allow selecting the same image again after removing it.
        if (pickerThread === surface.getThread() && surface.canAttach()) this.add(files, pickerThread, surface.canAttach);
        pickerThread = null;
      };
      input?.addEventListener?.("paste", event => {
        const files = ChatImageAttachments.clipboardFiles(event.clipboardData);
        if (!files.length) return;
        event.preventDefault();
        if (surface.canAttach()) this.add(files, surface.getThread(), surface.canAttach);
      });
      this.surfaces.add(surface);
      this.bindDocument();
      return () => { surface.highlight?.(false); this.surfaces.delete(surface); };
    }

    // Drag events are handled once at the document so a file dropped anywhere
    // never replaces the app with a browser file view.
    bindDocument() {
      if (this.documentBound) return;
      this.documentBound = true;
      const doc = this.document;
      const hasFiles = event => Array.from(event.dataTransfer?.types || []).includes("Files") ||
        Array.from(event.dataTransfer?.items || []).some(item => item.kind === "file");
      const accepting = target => {
        if (!target) return null;
        for (const surface of this.surfaces) {
          if (!surface.zone.hidden && surface.zone.contains(target)) return surface.canAttach() ? surface : null;
        }
        return null;
      };
      const highlight = active => { for (const surface of this.surfaces) surface.highlight?.(surface === active); };
      for (const type of ["dragenter", "dragover"]) doc.addEventListener(type, event => {
        if (!hasFiles(event)) return;
        event.preventDefault();
        const surface = accepting(event.target);
        event.dataTransfer.dropEffect = surface ? "copy" : "none";
        highlight(surface);
      });
      doc.addEventListener("dragleave", event => {
        if (!accepting(event.relatedTarget)) highlight(null);
      });
      doc.addEventListener("dragend", () => highlight(null));
      doc.addEventListener("drop", event => {
        highlight(null);
        if (!hasFiles(event) && !event.dataTransfer?.files?.length) return;
        event.preventDefault();
        const surface = accepting(event.target);
        if (surface) this.add(event.dataTransfer.files, surface.getThread(), surface.canAttach);
      });
    }

    // Pasted files attach and pasted text stays text: spreadsheets and rich
    // editors also place a rendered image beside copied text.
    static clipboardFiles(data) {
      if (!data || data.getData?.("text/plain")) return [];
      const files = Array.from(data.files || []);
      if (files.length) return files;
      return Array.from(data.items || []).filter(item => item.kind === "file").map(item => item.getAsFile?.()).filter(Boolean);
    }

    static appendPreviews(document, parent, images) {
      const valid = images.filter(image => isImageURL(image.url) || isImageReference(image.url));
      if (!valid.length) return;
      const gallery = document.createElement("div"); gallery.className = "message-images";
      for (const [index, item] of valid.entries()) {
        const image = document.createElement("img"); image.src = item.url;
        image.alt = item.name || "Attached image " + (index + 1); image.loading = "lazy"; image.decoding = "async";
        gallery.append(image);
      }
      parent.append(gallery);
    }
  }
  ChatImageAttachments.isImageURL = isImageURL;
  ChatImageAttachments.isImageReference = isImageReference;
  globalThis.ChatImageAttachments = ChatImageAttachments;
  if (typeof module !== "undefined") module.exports = ChatImageAttachments;
})();
