/* Topology Studio · Dark/light theme state & toggle. Classic script sharing the global scope; loaded before bootstrap.js. */

const THEME_STORAGE_KEY = "bswat-theme";
const THEME_DEFAULT = "dark";

function normalizeTheme(value) {
  return value === "light" ? "light" : "dark";
}

function detectSystemTheme() {
  try {
    if (typeof window !== "undefined" && typeof window.matchMedia === "function") {
      if (window.matchMedia("(prefers-color-scheme: light)").matches) return "light";
      if (window.matchMedia("(prefers-color-scheme: dark)").matches) return "dark";
    }
  } catch {
    /* ignore matchMedia errors */
  }
  return THEME_DEFAULT;
}

function readStoredTheme() {
  try {
    if (typeof localStorage !== "undefined") {
      const saved = localStorage.getItem(THEME_STORAGE_KEY);
      if (saved === "light" || saved === "dark") return saved;
      if (saved !== null) return normalizeTheme(saved);
    }
  } catch {
    /* ignore storage access errors */
  }
  return detectSystemTheme();
}

function writeStoredTheme(theme) {
  try {
    if (typeof localStorage !== "undefined") {
      localStorage.setItem(THEME_STORAGE_KEY, normalizeTheme(theme));
    }
  } catch {
    /* ignore storage access errors */
  }
}

function updateThemeToggleButton(theme) {
  if (typeof document === "undefined") return;
  const btn = document.getElementById("btn-theme-toggle");
  if (!btn) return;
  const label = theme === "light" ? t("theme.switchToDark") : t("theme.switchToLight");
  btn.setAttribute("aria-label", label);
  btn.setAttribute("title", label);
  btn.setAttribute("aria-pressed", theme === "light" ? "true" : "false");
}

function applyTheme(theme, options = {}) {
  const normalized = normalizeTheme(theme);
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.setAttribute("data-theme", normalized);
  }
  updateThemeToggleButton(normalized);
  if (options.persist !== false) {
    writeStoredTheme(normalized);
  }
  return normalized;
}

function getCurrentTheme() {
  if (typeof document !== "undefined" && document.documentElement) {
    const attr = document.documentElement.getAttribute("data-theme");
    if (attr === "light" || attr === "dark") return attr;
  }
  return readStoredTheme();
}

function toggleTheme() {
  const next = getCurrentTheme() === "light" ? "dark" : "light";
  return applyTheme(next, { persist: true });
}

function initTheme() {
  const theme = readStoredTheme();
  applyTheme(theme, { persist: false });
  if (typeof document !== "undefined") {
    const btn = document.getElementById("btn-theme-toggle");
    if (btn && !btn.dataset?.themeToggleBound) {
      if (btn.dataset) btn.dataset.themeToggleBound = "1";
      btn.addEventListener("click", () => {
        toggleTheme();
      });
    }
  }
  return theme;
}

if (typeof document !== "undefined") {
  initTheme();
}
