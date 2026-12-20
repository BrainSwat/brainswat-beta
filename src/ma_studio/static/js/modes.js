/* Topology Studio · Run/Build mode state, default mode rule & URL hash sync. Classic script sharing the global scope; loaded before bootstrap.js. */

const STUDIO_MODE_RUN = "run";
const STUDIO_MODE_BUILD = "build";
let _studioModeHashBound = false;

function normalizeStudioMode(mode) {
  return mode === STUDIO_MODE_BUILD ? STUDIO_MODE_BUILD : STUDIO_MODE_RUN;
}

function parseStudioModeFromHash(hash) {
  const cleaned = String(hash || "").replace(/^#/, "").trim().toLowerCase();
  return cleaned === STUDIO_MODE_RUN || cleaned === STUDIO_MODE_BUILD ? cleaned : null;
}

function determineDefaultStudioMode(canvasOrState) {
  const canvas = Array.isArray(canvasOrState?.cards)
    ? canvasOrState
    : Array.isArray(canvasOrState?.canvases)
    ? canvasOrState.canvases.find((c) => c.id === canvasOrState.active_canvas_id) || canvasOrState.canvases[0]
    : null;
  const cards = Array.isArray(canvas?.cards) ? canvas.cards : [];
  return cards.some((c) => c?.kind === "agent") && cards.some((c) => c?.kind === "project")
    ? STUDIO_MODE_RUN
    : STUDIO_MODE_BUILD;
}

function syncStudioModeHash(mode, { replace = false } = {}) {
  const targetHash = `#${normalizeStudioMode(mode)}`;
  if (typeof window === "undefined" || !window.location) return targetHash;
  if (window.location.hash !== targetHash) {
    if (replace && typeof history !== "undefined" && typeof history.replaceState === "function") {
      try {
        history.replaceState(null, "", targetHash);
      } catch {
        window.location.hash = targetHash;
      }
    } else {
      window.location.hash = targetHash;
    }
  }
  return targetHash;
}

function applyStudioModeDom(mode) {
  const next = normalizeStudioMode(mode);
  if (typeof document === "undefined") return next;
  document.getElementById("run-workspace")?.classList.toggle("hidden", next !== STUDIO_MODE_RUN);
  document.getElementById("build-workspace")?.classList.toggle("hidden", next !== STUDIO_MODE_BUILD);
  for (const [id, m] of [["btn-mode-run", STUDIO_MODE_RUN], ["btn-mode-build", STUDIO_MODE_BUILD]]) {
    const btn = document.getElementById(id);
    if (btn) {
      btn.classList.toggle("active", next === m);
      btn.setAttribute("aria-pressed", next === m ? "true" : "false");
    }
  }
  document.documentElement?.setAttribute("data-studio-mode", next);
  return next;
}

function setStudioMode(mode, { updateHash = true, replaceHash = false, render = true } = {}) {
  const next = normalizeStudioMode(mode);
  if (typeof closePhoneInspector === "function") closePhoneInspector();
  if (typeof appState !== "undefined") {
    appState.studioMode = next;
    if (appState.runMode) appState.runMode.moreMenuOpen = false;
  }
  applyStudioModeDom(next);
  if (updateHash) syncStudioModeHash(next, { replace: replaceHash });
  if (render && typeof renderAll === "function") renderAll({ forceInspector: true });
  return next;
}

function initStudioMode(stateOrCanvas = null) {
  const hashMode = typeof window !== "undefined" && window.location ? parseStudioModeFromHash(window.location.hash) : null;
  const target = hashMode || determineDefaultStudioMode(stateOrCanvas || (typeof appState !== "undefined" ? appState.data : null));
  setStudioMode(target, { updateHash: !hashMode, replaceHash: !hashMode, render: false });

  if (typeof document !== "undefined") {
    for (const [id, m] of [["btn-mode-run", STUDIO_MODE_RUN], ["btn-mode-build", STUDIO_MODE_BUILD]]) {
      const btn = document.getElementById(id);
      if (btn && !btn.dataset?.modeBound) {
        if (btn.dataset) btn.dataset.modeBound = "1";
        btn.addEventListener("click", () => setStudioMode(m));
      }
    }
  }
  if (typeof window !== "undefined" && typeof window.addEventListener === "function" && !_studioModeHashBound) {
    _studioModeHashBound = true;
    window.addEventListener("hashchange", () => {
      const fromHash = parseStudioModeFromHash(window.location?.hash || "");
      if (fromHash && (typeof appState === "undefined" || appState.studioMode !== fromHash)) {
        setStudioMode(fromHash, { updateHash: false, render: true });
      }
    });
  }
  return target;
}
