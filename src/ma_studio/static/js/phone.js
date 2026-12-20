/* Topology Studio · Phone behaviour (F51): the system Back gesture, the soft keyboard and the "more" menus. Classic script sharing the global scope; load order is set in index.html. */

/** The screens stacked on a phone, bottom first; each closes the way its own button does. */
function phoneLayers() {
  if (typeof document === "undefined" || !isPhoneLayout()) return [];
  const workspace = document.getElementById("run-workspace");
  const inRun = appState.studioMode !== "build";
  const layers = [];
  if (inRun && chatState.selectedId) layers.push(closeChatConversation);
  if (inRun && workspace?.classList.contains("inbox-open")) layers.push(closeInboxView);
  if (!inRun && phoneInspectorOpen) layers.push(closePhoneInspector);
  if (taskDrawerState.open) layers.push(() => closeTaskDrawer());
  return layers;
}

/** History entries this page has added, one per open screen. */
let phoneHistoryDepth = 0;

let phoneHistoryQueued = false;

/** Keep one history entry per open screen, so that Back closes the top one instead of leaving Studio. Called
 * whenever a screen opens or closes; one click may close one and open another, so it looks once the click is done. */
function syncPhoneHistory() {
  if (phoneHistoryQueued || typeof history === "undefined" || !history.pushState) return;
  phoneHistoryQueued = true;
  queueMicrotask(() => { phoneHistoryQueued = false; updatePhoneHistory(); });
}

function updatePhoneHistory() {
  const depth = phoneLayers().length;
  if (depth === phoneHistoryDepth) return;
  const change = depth - phoneHistoryDepth;
  const from = phoneHistoryDepth;
  phoneHistoryDepth = depth;
  if (change < 0) history.go(change);
  else for (let i = 1; i <= change; i += 1) history.pushState({ phoneLayer: from + i }, "");
}

function onPhoneBack(event) {
  const target = event.state?.phoneLayer || 0;
  if (target === phoneHistoryDepth) return; // our own history.go() arriving
  phoneHistoryDepth = target;
  // A window above the screens goes first; syncPhoneHistory puts the entry it used back.
  const modal = [...document.querySelectorAll(".modal-backdrop:not(.hidden)")].pop();
  if (modal) modal.querySelector(".modal-header .btn-icon")?.click();
  else for (let layers = phoneLayers(); layers.length > target; layers = phoneLayers()) layers.pop()();
  syncPhoneHistory();
}

/* ---------------- A card's settings: they slide in over the canvas, under the top bar ---------------- */

let phoneInspectorOpen = false;

function openPhoneInspector(entityId) {
  phoneInspectorOpen = true;
  appState.selection = { type: "card", id: entityId };
  renderCanvas();
  renderInspector();
  // After this tap's own click, which would otherwise land on the panel.
  setTimeout(() => document.querySelector(".sidebar-right")?.classList.toggle("phone-open", phoneInspectorOpen), 0);
  syncPhoneHistory();
}

function closePhoneInspector() {
  if (!phoneInspectorOpen) return;
  phoneInspectorOpen = false;
  const panel = document.querySelector(".sidebar-right");
  if (panel?.contains(document.activeElement)) document.activeElement.blur(); // saves what was typed, closes the keyboard
  panel?.classList.remove("phone-open");
  syncPhoneHistory();
}

/** Whether letting go after a swipe of `dx` pixels in `ms` closes a panel `width` wide: far enough, or a flick. */
function swipeCloses(dx, ms, width) {
  return dx > width * 0.35 || (dx > 40 && dx / Math.max(ms, 1) > 0.5);
}

/** The panel follows a finger that moves right; up and down stay scrolling. */
function setupPhoneInspector() {
  const panel = document.querySelector(".sidebar-right");
  document.getElementById("btn-inspector-back").addEventListener("click", closePhoneInspector);
  let swipe = null;
  const settle = () => {
    panel.classList.remove("phone-dragging");
    panel.style.removeProperty("transform");
  };
  panel.addEventListener("pointerdown", (e) => {
    if (!phoneInspectorOpen || e.pointerType !== "touch" || !e.isPrimary) return;
    swipe = { id: e.pointerId, x: e.clientX, y: e.clientY, at: e.timeStamp, dx: 0, moving: false };
  });
  panel.addEventListener("pointermove", (e) => {
    if (swipe?.id !== e.pointerId) return;
    swipe.dx = e.clientX - swipe.x;
    if (!swipe.moving) {
      const dy = Math.abs(e.clientY - swipe.y);
      if (Math.hypot(swipe.dx, dy) < 10) return;
      if (swipe.dx <= dy) { swipe = null; return; }
      swipe.moving = true;
      panel.setPointerCapture(e.pointerId);
      panel.classList.add("phone-dragging");
    }
    panel.style.transform = `translateX(${Math.max(0, swipe.dx)}px)`;
  });
  panel.addEventListener("pointerup", (e) => {
    if (swipe?.id !== e.pointerId) return;
    const { moving, dx, at } = swipe;
    swipe = null;
    if (!moving) return;
    settle();
    if (swipeCloses(dx, e.timeStamp - at, panel.clientWidth)) closePhoneInspector();
  });
  panel.addEventListener("pointercancel", () => { swipe = null; settle(); });
}

/** iOS keeps the page's height when its keyboard opens and slides the page up to show the input. The CSS gets the part
 * that is really visible, its height and where it starts, so the composer sits right on the keyboard. */
function fitPhoneKeyboard() {
  const view = window.visualViewport;
  const root = document.documentElement;
  const fits = Boolean(view) && Math.abs(view.scale - 1) < 0.01 && isPhoneLayout();
  root.style.setProperty("--visible-height", fits ? `${Math.round(view.height)}px` : "");
  root.style.setProperty("--visible-top", fits ? `${Math.max(0, Math.round(view.offsetTop))}px` : "");
  root.classList.toggle("keyboard-open", fits && root.clientHeight - view.height > 120);
}

function initPhone() {
  phoneHistoryDepth = history.state?.phoneLayer || 0; // a reload keeps the entries, not the screens
  window.addEventListener("popstate", onPhoneBack);
  setupPhoneInspector();
  window.visualViewport?.addEventListener("resize", fitPhoneKeyboard);
  window.visualViewport?.addEventListener("scroll", fitPhoneKeyboard);
  // Crossing the phone width changes what the header, the drawer and the input draw.
  window.matchMedia("(max-width: 760px)").addEventListener?.("change", () => {
    fitPhoneKeyboard();
    renderAll();
    syncPhoneHistory();
  });
  document.addEventListener("click", (e) => {
    for (const menu of document.querySelectorAll(".more-menu[open]")) {
      if (!menu.contains(e.target) || e.target.closest(".more-menu-list")) menu.open = false;
    }
  });
  syncPhoneHistory();
}
