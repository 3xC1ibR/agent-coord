"use strict";
(() => {
  const MAX_IMAGES = 4, MAX_BYTES = 5 * 1024 * 1024;
  const TYPES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);
  const EXTENSIONS = {png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", webp: "image/webp", gif: "image/gif"};
  const isImageURL = url => typeof url === "string" && /^data:image\/(png|jpeg|webp|gif);base64,[A-Za-z0-9+/]+=*$/.test(url);
  // Conversation reads address saved images by digest instead of embedding them.
  const isImageReference = url => typeof url === "string" &&
    /^\/api\/browser\/conversations\/[^/?#]+\/turns\/[^/?#]+\/images\/[0-9a-f]{64}$/.test(url);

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

    // Preview cards with per-image removal, rebuilt only when the draft changes.
    renderArea(area, id, enabled) {
      const items = this.items(id), previous = this.renderedAreas.get(area);
      if (previous?.id === id && previous.enabled === enabled && previous.items.length === items.length &&
          previous.items.every(([item, url], index) => item === items[index] && url === item.url)) return false;
      this.renderedAreas.set(area, {id, enabled, items: items.map(item => [item, item.url])});
      area.hidden = !items.length;
      area.replaceChildren();
      for (const item of items) {
        const card = this.document.createElement("div"); card.className = "image-attachment";
        if (item.url) {
          const image = this.document.createElement("img"); image.src = item.url; image.alt = item.name;
          card.append(image);
        } else {
          const loading = this.document.createElement("span"); loading.textContent = "Reading…"; card.append(loading);
        }
        const caption = this.document.createElement("span"); caption.textContent = item.name; caption.title = item.name;
        const remove = this.document.createElement("button"); remove.type = "button"; remove.textContent = "×";
        remove.setAttribute("aria-label", "Remove " + item.name); remove.disabled = !enabled;
        remove.onclick = () => this.remove(id, item);
        card.append(caption, remove); area.append(card);
      }
      return true;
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
