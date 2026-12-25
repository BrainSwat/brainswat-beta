// Runs before the page is drawn, so a chosen theme never flashes. Browsers keep it for good: rename it when it changes.
try {
  const theme = localStorage.getItem("bswat-theme");
  if (theme === "light" || theme === "dark") document.documentElement.dataset.theme = theme;
} catch { /* no storage: follow the system */ }
