/* Provider logo paths adapted from T3 Code, apps/web/src/components/Icons.tsx.
 * https://github.com/pingdotgg/t3code
 * MIT License
 * 
 * Copyright (c) 2026 T3 Tools Inc.
 * 
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 * 
 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.
 * 
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 * 
 */
"use strict";
(() => {
  const marks = {"codex": {"viewBox": "100 100 411 411", "path": "M252.794 108.802C289.191 99.0484 326.265 110.305 351.148 135.135C385.113 126.072 422.85 134.862 449.492 161.505C476.136 188.149 484.925 225.888 475.862 259.85V259.854C500.696 284.735 511.95 321.81 502.198 358.207C492.447 394.602 464.161 421.084 430.215 430.217C421.083 464.162 394.603 492.448 358.206 502.199C321.812 511.951 284.734 500.693 259.852 475.864C225.887 484.927 188.15 476.137 161.507 449.495C134.864 422.851 126.073 385.111 135.136 351.149C110.304 326.266 99.0496 289.192 108.801 252.795C118.552 216.4 146.84 189.918 180.784 180.785C189.917 146.841 216.396 118.553 252.794 108.802ZM374.292 407.145C374.292 411.271 372.092 415.086 368.517 417.148L283.723 466.102C302.487 480.585 327.555 486.459 352.217 479.852C386.997 470.532 410.068 439.312 410.555 405.006V317.717C410.555 315.08 409.125 312.621 406.843 311.303L374.292 292.509V407.145ZM251.868 415.897C248.296 417.959 243.893 417.959 240.317 415.897L155.526 366.942C152.366 390.436 159.811 415.08 177.866 433.136H177.863C203.325 458.594 241.896 462.962 271.85 446.232L347.449 402.586C349.735 401.268 351.148 398.8 351.148 396.163V358.579L251.868 415.897ZM368.602 220.628C366.319 219.309 363.474 219.318 361.191 220.637L328.641 239.431L427.921 296.749C431.496 298.811 433.697 302.627 433.697 306.752V404.661C455.622 395.654 473.244 376.881 479.851 352.218C489.169 317.442 473.668 281.85 444.201 264.274L368.602 220.628ZM177.303 206.34C155.377 215.348 137.756 234.122 131.148 258.783C121.832 293.561 137.331 329.153 166.799 346.727L242.398 390.373C244.68 391.692 247.525 391.684 249.807 390.366L282.357 371.572L183.078 314.253C179.504 312.189 177.303 308.375 177.303 304.251V206.34ZM259.849 279.145V331.858L305.5 358.213L351.15 331.858V279.145L305.5 252.789L259.849 279.145ZM327.276 144.9C308.512 130.418 283.445 124.543 258.782 131.15C224.002 140.471 200.931 171.691 200.445 205.995V293.286C200.445 295.923 201.875 298.381 204.158 299.7L236.707 318.493V203.856C236.707 199.731 238.909 195.916 242.483 193.853L327.276 144.9ZM433.137 177.867C407.675 152.407 369.103 148.038 339.149 164.769L263.55 208.415C261.265 209.734 259.852 212.202 259.852 214.838V252.423L359.132 195.105C362.703 193.041 367.108 193.041 370.682 195.105L455.473 244.06C458.635 220.567 451.189 195.922 433.135 177.867H433.137Z"}, "claude": {"viewBox": "0 0 256 257", "path": "m50.228 170.321 50.357-28.257.843-2.463-.843-1.361h-2.462l-8.426-.518-28.775-.778-24.952-1.037-24.175-1.296-6.092-1.297L0 125.796l.583-3.759 5.12-3.434 7.324.648 16.202 1.101 24.304 1.685 17.629 1.037 26.118 2.722h4.148l.583-1.685-1.426-1.037-1.101-1.037-25.147-17.045-27.22-18.017-14.258-10.37-7.713-5.25-3.888-4.925-1.685-10.758 7-7.713 9.397.649 2.398.648 9.527 7.323 20.35 15.75L94.817 91.9l3.889 3.24 1.555-1.102.195-.777-1.75-2.917-14.453-26.118-15.425-26.572-6.87-11.018-1.814-6.61c-.648-2.723-1.102-4.991-1.102-7.778l7.972-10.823L71.42 0 82.05 1.426l4.472 3.888 6.61 15.101 10.694 23.786 16.591 32.34 4.861 9.592 2.592 8.879.973 2.722h1.685v-1.556l1.36-18.211 2.528-22.36 2.463-28.776.843-8.1 4.018-9.722 7.971-5.25 6.222 2.981 5.12 7.324-.713 4.73-3.046 19.768-5.962 30.98-3.889 20.739h2.268l2.593-2.593 10.499-13.934 17.628-22.036 7.778-8.749 9.073-9.657 5.833-4.601h11.018l8.1 12.055-3.628 12.443-11.342 14.388-9.398 12.184-13.48 18.147-8.426 14.518.778 1.166 2.01-.194 30.46-6.481 16.462-2.982 19.637-3.37 8.88 4.148.971 4.213-3.5 8.62-20.998 5.184-24.628 4.926-36.682 8.685-.454.324.519.648 16.526 1.555 7.065.389h17.304l32.21 2.398 8.426 5.574 5.055 6.805-.843 5.184-12.962 6.611-17.498-4.148-40.83-9.721-14-3.5h-1.944v1.167l11.666 11.406 21.387 19.314 26.767 24.887 1.36 6.157-3.434 4.86-3.63-.518-23.526-17.693-9.073-7.972-20.545-17.304h-1.36v1.814l4.73 6.935 25.017 37.59 1.296 11.536-1.814 3.76-6.481 2.268-7.13-1.297-14.647-20.544-15.1-23.138-12.185-20.739-1.49.843-7.194 77.448-3.37 3.953-7.778 2.981-6.48-4.925-3.436-7.972 3.435-15.749 4.148-20.544 3.37-16.333 3.046-20.285 1.815-6.74-.13-.454-1.49.194-15.295 20.999-23.267 31.433-18.406 19.702-4.407 1.75-7.648-3.954.713-7.064 4.277-6.286 25.47-32.405 15.36-20.092 9.917-11.6-.065-1.686h-.583L44.07 198.125l-12.055 1.555-5.185-4.86.648-7.972 2.463-2.593 20.35-13.999-.064.065Z"}};
  // Google artwork: https://developers.google.com/static/identity/images/branding_guideline_sample_lt_sq_sl.svg
  marks.antigravity = {"viewBox": "10 10 20 20", "paths": [{"path": "M29.6 20.2273C29.6 19.5182 29.5364 18.8364 29.4182 18.1818H20V22.05H25.3818C25.15 23.3 24.4455 24.3591 23.3864 25.0682V27.5773H26.6182C28.5091 25.8364 29.6 23.2727 29.6 20.2273Z", "fill": "var(--brand-google-blue)"}, {"path": "M20 30C22.7 30 24.9636 29.1045 26.6181 27.5773L23.3863 25.0682C22.4909 25.6682 21.3454 26.0227 20 26.0227C17.3954 26.0227 15.1909 24.2636 14.4045 21.9H11.0636V24.4909C12.7091 27.7591 16.0909 30 20 30Z", "fill": "var(--brand-google-green)"}, {"path": "M14.4045 21.9C14.2045 21.3 14.0909 20.6591 14.0909 20C14.0909 19.3409 14.2045 18.7 14.4045 18.1V15.5091H11.0636C10.3864 16.8591 10 18.3864 10 20C10 21.6136 10.3864 23.1409 11.0636 24.4909L14.4045 21.9Z", "fill": "var(--brand-google-yellow)"}, {"path": "M20 13.9773C21.4681 13.9773 22.7863 14.4818 23.8227 15.4727L26.6909 12.6045C24.9591 10.9909 22.6954 10 20 10C16.0909 10 12.7091 12.2409 11.0636 15.5091L14.4045 18.1C15.1909 15.7364 17.3954 13.9773 20 13.9773Z", "fill": "var(--brand-google-red)"}]};
  // A simple K monogram keeps Kimi distinct in the provider picker.
  marks.kimi = {viewBox: "0 0 24 24", path: "M4 3h4v7l8-7h5l-10 9 10 9h-5l-8-7v7H4z"};
  marks.muse = {viewBox: "0 0 24 24", path: "M3 21V3h4l5 9 5-9h4v18h-4V11l-5 9-5-9v10z"};
  function logo(client, label = null) {
    const mark = Object.hasOwn(marks, client) ? marks[client] : null;
    if (!mark) return null;
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", mark.viewBox);
    svg.setAttribute("class", "provider-logo provider-logo-" + client);
    svg.setAttribute("focusable", "false");
    if (label) {
      svg.setAttribute("role", "img");
      svg.setAttribute("aria-label", label);
      const title = document.createElementNS(svg.namespaceURI, "title");
      title.textContent = label;
      svg.append(title);
    } else svg.setAttribute("aria-hidden", "true");
    for (const part of mark.paths || [{path: mark.path}]) {
      const path = document.createElementNS(svg.namespaceURI, "path");
      path.setAttribute("d", part.path);
      path.setAttribute("fill-rule", "evenodd");
      if (part.fill) path.setAttribute("fill", part.fill);
      svg.append(path);
    }
    return svg;
  }
  globalThis.providerLogo = logo;
  function effortName(value) {
    const names = {minimal: "Minimal", low: "Low", medium: "Medium", high: "High", xhigh: "Extra high", max: "Max"};
    return Object.hasOwn(names, value) ? names[value] : value;
  }
  function createPicker(prefix) {
    const isModel = prefix === "model", label = isModel ? "Model" : "Effort";
    const select = document.getElementById(prefix + "-picker");
    const trigger = document.getElementById(prefix + "-trigger");
    const menu = document.getElementById(prefix + "-menu");
    document.body.append(menu); // Keep the popup clear of the composer's overflow boundaries.
    const el = (tag, className, text) => {
      const node = document.createElement(tag); node.className = className;
      if (text != null) node.textContent = text;
      return node;
    };
    const options = () => [...menu.querySelectorAll('[role="option"]')];
    function close(focus = false) {
      menu.hidden = true; trigger.setAttribute("aria-expanded", "false");
      if (focus) trigger.focus();
    }
    // Overlay scrollbars leave no gutter when idle. Keep a position mark in
    // the existing padding, without replacing the browser's scroll controls.
    let scrollRange = 0, markerTravel = 0;
    function moveMarker() {
      if (!scrollRange) return;
      const progress = Math.min(1, Math.max(0, menu.scrollTop / scrollRange));
      menu.style.setProperty("--model-scroll-offset", progress * markerTravel + "px");
    }
    function sizeMarker() {
      const height = menu.clientHeight, total = menu.scrollHeight;
      const gutter = menu.offsetWidth - menu.clientWidth - 2 * menu.clientLeft;
      scrollRange = gutter > 0 ? 0 : total - height;
      menu.classList.toggle("model-scrollable", scrollRange > 0);
      if (!scrollRange) return;
      const bounds = menu.getBoundingClientRect();
      const inset = parseFloat(getComputedStyle(menu).getPropertyValue("--space-2"));
      const track = height - 2 * inset;
      const size = Math.max(2 * inset, track * height / total);
      markerTravel = track - size;
      menu.style.setProperty("--model-scroll-right", bounds.right - menu.clientLeft + "px");
      menu.style.setProperty("--model-scroll-top", bounds.top + menu.clientTop + "px");
      menu.style.setProperty("--model-scroll-size", size + "px");
      moveMarker();
    }
    if (isModel) menu.addEventListener("scroll", moveMarker, {passive: true});
    function position(anchor = document.activeElement) {
      const rect = trigger.getBoundingClientRect(), gap = 8, edge = 12;
      const viewport = window.visualViewport;
      const width = viewport?.width || window.innerWidth, height = viewport?.height || window.innerHeight;
      const left = viewport?.offsetLeft || 0, top = viewport?.offsetTop || 0;
      const bottom = top + height - edge;
      let ceiling = top + edge;
      if (isModel) {
        const header = trigger.closest(".conversation")?.querySelector(".conversation-head");
        const boundary = (header?.getBoundingClientRect().bottom || 0) + gap;
        // On very short viewports keep room for at least a heading and a choice.
        if (boundary + 80 <= bottom) ceiling = Math.max(ceiling, boundary);
      }
      const above = Math.min(rect.top - gap, bottom) - ceiling;
      const below = bottom - Math.max(rect.bottom + gap, ceiling);
      const upwards = above >= Math.min(320, below);
      const panelWidth = isModel ? (menu.childElementCount > 1 ? 360 : 288) : (width <= 480 ? width : 288);
      menu.style.width = Math.min(panelWidth, width - edge * 2) + "px";
      const limit = Math.min(isModel ? 600 : 360, bottom - ceiling);
      menu.style.maxHeight = Math.min(limit, Math.max(isModel ? 80 : 50, upwards ? above : below)) + "px";
      if (isModel && anchor?.matches('[role="option"]') && menu.contains(anchor) && menu.scrollHeight > menu.clientHeight) {
        fitModelGroups(anchor);
      }
      menu.style.left = Math.max(left + edge, Math.min(rect.left, left + width - menu.offsetWidth - edge)) + "px";
      const y = upwards ? rect.top - gap - menu.offsetHeight : rect.bottom + gap;
      menu.style.top = Math.max(ceiling, Math.min(y, bottom - menu.offsetHeight)) + "px";
      if (!isModel && anchor === document.activeElement && menu.contains(anchor)) revealEffort(anchor);
      if (isModel && anchor === document.activeElement) revealModel();
      if (isModel) sizeMarker();
    }
    function fitModelGroups(anchor) {
      // Include preceding providers when the active group still fits. Measure
      // in scroll coordinates so sticky headings do not shift the boundaries.
      const available = menu.clientHeight, group = anchor.parentElement;
      const end = group.nextElementSibling ? group.offsetTop + group.offsetHeight : menu.scrollHeight;
      let first = group;
      while (first.previousElementSibling && end - first.previousElementSibling.offsetTop <= available) {
        first = first.previousElementSibling;
      }
      let start = first.offsetTop;
      const rows = options();
      let fit;
      if (menu.scrollHeight - start <= available) {
        // At the catalog end, align the first complete row below its sticky heading.
        const row = rows.find(item => menu.scrollHeight - item.offsetTop + item.parentElement.firstElementChild.offsetHeight <= available);
        if (row) start = row.offsetTop - row.parentElement.firstElementChild.offsetHeight;
        fit = menu.scrollHeight - start;
      } else {
        const last = rows.findLast(row => row.offsetTop + row.offsetHeight - start <= available);
        fit = last && last.offsetTop + last.offsetHeight - start;
      }
      if (fit > available * 0.75) menu.style.maxHeight = (fit + menu.offsetHeight - available) + "px";
      if (anchor !== document.activeElement) menu.scrollTop = start;
    }
    function revealModel() {
      const row = document.activeElement;
      if (!menu.contains(row) || !row.matches('[role="option"]')) return;
      const group = row.parentElement, heading = group.firstElementChild;
      const previous = row.previousElementSibling === heading
        ? group.previousElementSibling?.lastElementChild : row.previousElementSibling;
      const next = row.nextElementSibling || group.nextElementSibling?.querySelector('[role="option"]');
      const height = menu.clientHeight, inset = heading.offsetHeight;
      const sticky = row.offsetHeight + inset <= height;
      // Reserve space for the neighboring choices, including the preceding
      // provider's pinned heading when moving across a group boundary.
      let start = row.offsetTop - (sticky ? inset : 0);
      let end = row.offsetTop + row.offsetHeight;
      const before = previous && previous.offsetTop - previous.parentElement.firstElementChild.offsetHeight;
      const after = next && next.offsetTop + next.offsetHeight;
      if (!next && menu.scrollHeight - start <= height) end = menu.scrollHeight;
      if (next && after - start <= height) end = after;
      if (previous && end - before <= height) start = before;
      const scroll = Math.max(end - height, Math.min(start, menu.scrollTop));
      menu.classList.toggle("model-heading-static", !sticky);
      menu.scrollTop = scroll;
    }
    function revealEffort(row) {
      const end = row.offsetTop + row.offsetHeight;
      const start = !row.dataset.value && end <= menu.clientHeight ? 0 : row.offsetTop;
      menu.scrollTop = Math.min(start, Math.max(menu.scrollTop, end - menu.clientHeight));
    }
    function focusChoice(choice) {
      choice?.focus({preventScroll: true});
      if (isModel) revealModel();
      else if (choice) revealEffort(choice);
    }
    let signature = "";
    function sync(saving = false) {
      // Native disabling blurs the trigger. Keep its current focus during a
      // save so completion never needs to reclaim focus from another control.
      const retainFocus = !isModel && saving && select.disabled && document.activeElement === trigger;
      trigger.disabled = select.disabled && !retainFocus;
      if (!isModel) trigger.setAttribute("aria-disabled", String(select.disabled));
      if (select.disabled) close();
      const selected = select.selectedOptions[0];
      const groups = isModel ? [...select.querySelectorAll("optgroup")].map(group => ({label: group.label,
        options: [...group.children].map(option => ({value: option.value, label: option.label}))})) : [{options: [...select.options].map(option => ({value: option.value, label: option.textContent, disabled: option.disabled}))}];
      const next = JSON.stringify([groups, select.value]);
      if (next === signature) return;
      signature = next;
      const focused = menu.contains(document.activeElement) ? document.activeElement.dataset.value : null;
      const client = isModel && selected ? JSON.parse(selected.value)[0] : "codex";
      trigger.replaceChildren(...(isModel ? [logo(client) || logo("codex")] : []), el("span", "model-trigger-name", selected?.textContent || label));
      const name = isModel ? selected?.label : selected?.textContent;
      trigger.setAttribute("aria-label", !isModel && selected?.value && name
        ? name[0].toUpperCase() + name.slice(1) + " effort"
        : label + ": " + (name || "Choose " + label.toLowerCase()));
      menu.replaceChildren();
      for (const [index, group] of groups.entries()) {
        const provider = isModel ? JSON.parse(group.options[0]?.value || '["codex"]')[0] : null;
        const section = el("div", "model-group"); section.setAttribute("role", "group");
        const heading = el("div", "model-group-heading"); heading.id = prefix + "-group-" + index;
        if (isModel) heading.append(logo(provider) || logo("codex"), el("span", "", provider === "muse" ? "Meta · Muse Code" : provider === "kimi" ? "Kimi Code" : provider === "antigravity" ? "Google Antigravity" : provider === "claude" ? "Claude" : "OpenAI"));
        else heading.textContent = "Reasoning effort";
        section.setAttribute("aria-labelledby", heading.id); section.append(heading);
        for (const option of group.options) {
          const button = el("button", "model-option"); button.type = "button"; button.tabIndex = -1;
          button.dataset.value = option.value; button.setAttribute("role", "option");
          button.setAttribute("aria-selected", String(option.value === select.value));
          const optionName = el("span", "model-option-name", option.label);
          if (!isModel) {
            const configured = !option.value && select.dataset.configuredEffort;
            if (configured) {
              optionName.textContent = "Follow configuration";
              optionName.append(el("span", "model-detail", effortName(configured)));
            } else if (option.value) optionName.textContent = effortName(option.value);
            if (option.disabled) {
              button.setAttribute("aria-disabled", "true");
              optionName.append(el("span", "model-detail", "Unavailable"));
            }
          }
          const separator = isModel ? option.label.indexOf(" · ") : -1;
          if (separator > 0) {
            optionName.textContent = option.label.slice(0, separator);
            optionName.append(el("span", "model-detail", option.label.slice(separator + 3)));
          }
          button.append(optionName, el("span", "model-check", option.value === select.value ? "✓" : ""));
          button.lastChild.setAttribute("aria-hidden", "true");
          button.onclick = () => {
            if (select.disabled || option.disabled) return;
            select.value = option.value; close(true);
            select.dispatchEvent(new Event("change", {bubbles: true}));
          };
          section.append(button);
        }
        menu.append(section);
      }
      if (!menu.hidden) {
        const choice = focused != null && (options().find(option => option.dataset.value === focused) || options()[0]);
        position(choice || undefined);
        if (choice) focusChoice(choice);
      }
    }
    function open(last = false) {
      if (trigger.disabled || select.disabled) return;
      select.onfocus?.(); sync(); menu.hidden = false;
      trigger.setAttribute("aria-expanded", "true");
      const choices = options();
      const choice = last ? choices.at(-1) : choices.find(option => option.getAttribute("aria-selected") === "true") || choices[0];
      position(choice);
      focusChoice(choice);
    }
    trigger.onclick = () => menu.hidden ? open() : close();
    trigger.onkeydown = event => {
      if (["ArrowDown", "ArrowUp"].includes(event.key)) { event.preventDefault(); open(event.key === "ArrowUp"); }
    };
    menu.onkeydown = event => {
      const choices = options(), index = choices.indexOf(document.activeElement);
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); close(true); return; }
      if (event.key === "Tab") { close(true); return; }
      const target = event.key === "Home" ? 0 : event.key === "End" ? choices.length - 1 :
        event.key === "ArrowDown" ? (index + 1) % choices.length : event.key === "ArrowUp" ? (index - 1 + choices.length) % choices.length : null;
      if (target != null) { event.preventDefault(); focusChoice(choices[target]); }
    };
    document.addEventListener("pointerdown", event => {
      if (!menu.hidden && !menu.contains(event.target) && !trigger.contains(event.target)) close();
    });
    document.addEventListener("focusin", event => {
      if (!menu.hidden && !menu.contains(event.target) && !trigger.contains(event.target)) close();
    });
    let pendingPosition = false;
    function reposition() {
      if (menu.hidden || pendingPosition) return;
      if (!isModel) return position();
      pendingPosition = true;
      requestAnimationFrame(() => {
        pendingPosition = false;
        if (!menu.hidden) position();
      });
    }
    window.addEventListener("resize", reposition);
    window.visualViewport?.addEventListener("resize", reposition);
    window.visualViewport?.addEventListener("scroll", reposition);
    return {sync, close};
  }
  globalThis.modelPicker = createPicker("model");
  globalThis.effortPicker = createPicker("effort");
})();
