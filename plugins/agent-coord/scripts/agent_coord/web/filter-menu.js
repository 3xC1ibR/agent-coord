"use strict";

function createFilterMenu(doc) {
  const menu = doc.getElementById("filter-menu");
  const toggle = doc.getElementById("filter-toggle");
  const clear = doc.getElementById("clear-filters");
  const view = doc.getElementById("view");
  const phase = doc.getElementById("phase-filter");
  const repository = doc.getElementById("repository");
  const project = doc.getElementById("project");

  const projectDialog = doc.getElementById("project-dialog");
  const groups = doc.getElementById("groups-menu");
  const groupToggle = doc.getElementById("groups-menu-toggle");
  const toolbarLabel = groupToggle.textContent;
  const win = doc.defaultView;
  const panel = menu.querySelector(".filter-panel");
  const welcome = doc.getElementById("welcome");

  function positionPanel() {
    if (!menu.open) return;
    const anchor = menu.getBoundingClientRect();
    const bounds = welcome.contains(menu) ? welcome.getBoundingClientRect() :
      {top: 0, bottom: win.innerHeight, left: 0, right: win.innerWidth};
    const toolbar = menu.closest(".workspace-tools");
    // A sticky bottom toolbar sits inside the scrolling overview. Its panel
    // needs the top layer to clear both that clip and the stacked tab bars.
    const bottomBar = toolbar && panel.showPopover && win.getComputedStyle(toolbar).position === "sticky";
    if (bottomBar && !panel.matches(":popover-open")) {
      panel.popover = "manual";
      panel.showPopover();
    } else if (!bottomBar && panel.popover) {
      panel.removeAttribute("popover");
    }
    const above = bottomBar ? toolbar.getBoundingClientRect().top : anchor.top - bounds.top;
    const below = bounds.bottom - anchor.bottom;
    panel.classList.toggle("above", above > below);
    if (bottomBar) panel.style.setProperty("--filter-bottom", win.innerHeight - above + "px");
    panel.style.setProperty("--filter-height", Math.max(above, below) + "px");
    panel.style.setProperty("--filter-width", bounds.right - bounds.left + "px");
    const gap = parseFloat(win.getComputedStyle(panel).paddingTop);
    const right = Math.min(bounds.right - gap, Math.max(anchor.right, bounds.left + gap + panel.offsetWidth));
    panel.style.setProperty("--filter-right", (bottomBar ? win.innerWidth : anchor.right) - right + "px");
  }

  // Store the scroll range that kept the field visible in the previous layout.
  // Reading scrollTop at resize time also catches wheel input before its scroll event.
  let focusRange;
  function revealFocus(resizing = false) {
    const focused = doc.activeElement;
    if (!menu.open || !panel.contains(focused) || !focused.matches(":focus-visible")) return;
    const field = focused.getBoundingClientRect();
    const box = panel.getBoundingClientRect();
    const scroll = panel.scrollTop;
    const wasVisible = focusRange?.focused === focused &&
      scroll >= focusRange.min && scroll <= focusRange.max;
    const min = Math.ceil(scroll + field.bottom - box.bottom + panel.clientTop);
    const max = Math.floor(scroll + field.top - box.top - panel.clientTop);
    focusRange = {focused, min, max};
    if ((resizing && !wasVisible) || panel.matches(":active") || min > max) return;
    if (scroll < min) panel.scrollTop = min;
    else if (scroll > max) panel.scrollTop = max;
  }

  function updateOverflow() {
    if (!menu.open) return;
    panel.classList.toggle("has-more", panel.scrollHeight - panel.clientHeight - panel.scrollTop > 1);
  }

  panel.addEventListener("scroll", updateOverflow);
  const resize = new win.ResizeObserver(() => {
    positionPanel();
    revealFocus(true);
    updateOverflow();
  });
  menu.addEventListener("toggle", () => {
    focusRange = null;
    resize.disconnect();
    win.removeEventListener("resize", positionPanel);
    // Layout changes can move the shared disclosure before this toggle fires.
    const embedded = menu.open && menu.contains(groups);
    const label = embedded ? "Browse groups" : toolbarLabel;
    if (groupToggle.textContent !== label) groupToggle.textContent = label;
    if (!menu.open) {
      if (panel.popover) panel.removeAttribute("popover");
      delete panel.dataset.positioned;
      if (menu.contains(groups)) groups.open = false;
      return;
    }
    // SavedViews moves these same controls between toolbars at its breakpoints.
    // SavedViews rebuilds the options. The visible label already names this picker.
    const placeholder = panel.querySelector('#saved-filter option[value=""]');
    if (placeholder) placeholder.label = "Choose…";
    const picker = panel.querySelector(".mobile-view-picker");
    if (picker) panel.querySelector(".filter-fields").prepend(picker);
    if (embedded) panel.querySelector(".filter-group-actions").prepend(groups);
    panel.querySelector(".filter-arrangement").append(doc.getElementById("group-by-domain"));
    panel.dataset.positioned = "";
    positionPanel();
    panel.scrollTop = 0;
    resize.observe(menu);
    resize.observe(panel);
    // Nested Groups can grow without changing the capped panel height.
    for (const section of panel.children) resize.observe(section);
    resize.observe(welcome);
    win.addEventListener("resize", positionPanel);
  });
  panel.addEventListener("focusin", () => revealFocus());

  clear.addEventListener("click", () => {
    const reload = view.value !== "active";
    view.value = "active";
    phase.value = "";
    repository.value = "";
    project.value = "";
    (reload ? view : phase).dispatchEvent(new Event("change", {bubbles: true}));
    menu.open = false;
    toggle.focus();
  });
  // Keep the New group opener available for native dialog focus restoration.
  doc.addEventListener("pointerdown", event => {
    if (menu.open && !projectDialog.open && !menu.contains(event.target)) menu.open = false;
  });
  doc.addEventListener("keydown", event => {
    if (event.key !== "Escape" || !menu.open || projectDialog.open || event.defaultPrevented) return;
    if (groups.open && menu.contains(groups)) return;
    menu.open = false;
    toggle.focus();
    event.preventDefault();
  });
}

if (typeof module !== "undefined") module.exports = createFilterMenu;
else createFilterMenu(document);
