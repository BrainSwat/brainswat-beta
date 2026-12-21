/* Topology Studio · Event wiring and startup; loaded last. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Bootstrap ---------------- */

async function bootstrap() {
  if (typeof initI18n === "function") initI18n();
  if (typeof initTheme === "function") initTheme();
  fillUiIcons();
  initPhone();
  setupCanvasInteractions();

  document.querySelectorAll("[data-add-card]").forEach((btn) => {
    btn.addEventListener("click", () =>
      btn.dataset.addCard === "project" ? openProjectCardModal() : addNewCard(btn.dataset.addCard),
    );
  });
  document.getElementById("btn-add-machine")?.addEventListener("click", () => openNodeHub("pair"));
  bindProjectShelf();
  bindSignIn();

  document.getElementById("btn-canvas-dropdown")?.addEventListener("click", (e) => {
    e.stopPropagation();
    appState.canvasDropdownOpen = !appState.canvasDropdownOpen;
    renderBuildToolbar();
  });
  document.getElementById("canvas-dropdown-menu")?.addEventListener("click", (e) => e.stopPropagation());
  document.getElementById("btn-close-canvas-settings")?.addEventListener("click", closeCanvasSettingsModal);
  document.getElementById("btn-done-canvas-settings")?.addEventListener("click", closeCanvasSettingsModal);
  document.getElementById("canvas-settings-modal")?.addEventListener("click", (e) => {
    if (e.target.id === "canvas-settings-modal") closeCanvasSettingsModal();
  });

  document.getElementById("btn-infra-float-pair")?.addEventListener("click", () => {
    appState.selection = { type: "infra_host", hostKey: "host:broker-local", nodeId: "" };
    renderCanvas();
    renderInspector();
  });
  document.getElementById("btn-infra-float-ssh")?.addEventListener("click", () => {
    addNewCard("env", { workerNodeId: "", envType: "ssh", placeOnProject: false });
  });
  document.getElementById("btn-infra-float-refresh")?.addEventListener("click", async () => {
    await refreshNodeHubData({ silent: true });
    await refreshLiveSnapshot({ silent: true });
    renderAll({ forceInspector: true });
    showToast(t("bootstrap.refreshedInfra"), "info");
  });

  document.getElementById("topbar-canvas").addEventListener("change", (event) => selectCanvas(event.target.value));
  document.getElementById("governing-banner")?.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-governing-switch]");
    if (btn) switchGoverningCanvas(btn.dataset.governingSwitch, btn.dataset.canvasId, btn);
  });
  document.getElementById("live-run-project").addEventListener("change", async (event) => {
    const pid = event.target.value || null;
    const activeCanvas = getActiveCanvas();
    if (activeCanvas && pid && getCanvasProjects(activeCanvas).has(pid)) {
      appState.live.projectByCanvas.set(activeCanvas.id, pid);
    }
    if (appState.selection?.type === "task") {
      if (typeof closeTaskDrawer === "function") closeTaskDrawer({ render: false });
      else appState.selection = null;
    }
    appState.focusedRunId = null;
    appState.live.selectedTaskDetail = null;
    renderAll({ forceInspector: true });
    await refreshLiveSnapshot();
  });

  document.getElementById("broker-conn").addEventListener("click", (e) => {
    e.stopPropagation();
    toggleBrokerConnPopover();
  });
  document.getElementById("btn-topbar-inbox")?.addEventListener("click", () => {
    if (typeof navigateToInbox === "function") navigateToInbox();
  });
  document.getElementById("btn-inbox-back")?.addEventListener("click", () => {
    if (typeof closeInboxView === "function") closeInboxView();
  });
  document.getElementById("broker-conn-popover")?.addEventListener("click", (e) => e.stopPropagation());
  const closePhoneMenu = () => {
    const menu = document.getElementById("phone-overflow-menu");
    const btn = document.getElementById("btn-phone-more");
    if (menu) menu.classList.add("hidden");
    if (btn) btn.setAttribute("aria-expanded", "false");
  };
  document.getElementById("btn-phone-more")?.addEventListener("click", (e) => {
    e.stopPropagation();
    const menu = document.getElementById("phone-overflow-menu");
    const btn = document.getElementById("btn-phone-more");
    if (!menu) return;
    const willOpen = menu.classList.contains("hidden");
    menu.classList.toggle("hidden", !willOpen);
    btn?.setAttribute("aria-expanded", willOpen ? "true" : "false");
    const themeBtn = document.getElementById("btn-phone-theme");
    const langBtn = document.getElementById("btn-phone-lang");
    if (themeBtn && typeof getCurrentTheme === "function") {
      themeBtn.textContent = getCurrentTheme() === "light" ? t("theme.switchToDark") : t("theme.switchToLight");
    }
    if (langBtn) {
      const topLang = document.getElementById("btn-lang-toggle");
      langBtn.textContent = topLang?.title || topLang?.textContent || "EN / 中文";
    }
  });
  document.getElementById("phone-overflow-menu")?.addEventListener("click", (e) => e.stopPropagation());
  document.getElementById("btn-phone-new-run")?.addEventListener("click", () => {
    closePhoneMenu();
    if (typeof openDispatchModal === "function") openDispatchModal();
  });
  document.getElementById("btn-phone-theme")?.addEventListener("click", () => {
    closePhoneMenu();
    if (typeof toggleTheme === "function") toggleTheme();
  });
  document.getElementById("btn-phone-lang")?.addEventListener("click", () => {
    closePhoneMenu();
    document.getElementById("btn-lang-toggle")?.click();
  });

  document.addEventListener("click", () => {
    closePhoneMenu();
    if (appState.brokerPopoverOpen) {
      appState.brokerPopoverOpen = false;
      renderBrokerConnPopover();
    }
    if (appState.canvasDropdownOpen) {
      appState.canvasDropdownOpen = false;
      renderBuildToolbar();
    }
  });
  document.getElementById("btn-run-refresh")?.addEventListener("click", () => reconnectBroker({ quiet: true }));
  document.getElementById("btn-resume-circuit").addEventListener("click", resumeLiveCircuit);

  document.getElementById("btn-guide-node-hub")?.addEventListener("click", () => openNodeHub("executors"));
  document.getElementById("btn-guide-new-project")?.addEventListener("click", () => openProjectCardModal());
  document.getElementById("btn-close-node-hub").addEventListener("click", closeNodeHub);
  document.getElementById("btn-done-node-hub").addEventListener("click", closeNodeHub);
  document.getElementById("nh-tab-pair").addEventListener("click", () => {
    appState.nodeHub.tab = "pair";
    renderNodeHubModal();
  });
  document.getElementById("nh-tab-executors").addEventListener("click", async () => {
    appState.nodeHub.tab = "executors";
    renderNodeHubModal();
    await refreshNodeHubData({ silent: true });
  });
  document.getElementById("nh-tab-debug").addEventListener("click", async () => {
    appState.nodeHub.tab = "debug";
    renderNodeHubModal();
    await refreshNodeHubData({ silent: true });
  });
  document.getElementById("btn-nh-refresh").addEventListener("click", () => refreshNodeHubData());
  if (typeof bindDispatchModalEvents === "function") bindDispatchModalEvents();
  if (typeof bindMobileLoginEvents === "function") bindMobileLoginEvents();
  if (typeof bindFeedback === "function") bindFeedback();
  document.getElementById("btn-new-run").addEventListener("click", () => {
    if (typeof openDispatchModal === "function") openDispatchModal();
  });

  document.getElementById("btn-close-task-session")?.addEventListener("click", closeTaskSessionModal);
  document.getElementById("task-session-modal")?.addEventListener("click", (e) => {
    if (e.target.id === "task-session-modal") closeTaskSessionModal();
  });

  document.getElementById("btn-sync-prompt-banner")?.addEventListener("click", () => openSyncModal(null));
  document.getElementById("btn-close-sync-modal").addEventListener("click", () =>
    document.getElementById("sync-modal").classList.add("hidden")
  );
  document.getElementById("btn-cancel-sync").addEventListener("click", () =>
    document.getElementById("sync-modal").classList.add("hidden")
  );

  document.getElementById("btn-confirm-sync").addEventListener("click", removeOldInstructionFiles);

  const fitCanvasToCards = () => {
    const viewport = document.getElementById("canvas-viewport");
    const active = typeof getActiveCanvas === "function" ? getActiveCanvas() : null;
    const cards = Array.isArray(active?.cards) ? active.cards : [];
    const vw = viewport?.clientWidth || 0;
    const vh = viewport?.clientHeight || 0;
    if (!cards.length || vw < 120 || vh < 120) {
      appState.pan = { x: 20, y: 18 };
      appState.zoom = 0.95;
      applyStageTransform();
      return;
    }
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const c of cards) {
      const x = Number(c.x) || 0;
      const y = Number(c.y) || 0;
      minX = Math.min(minX, x);
      minY = Math.min(minY, y);
      maxX = Math.max(maxX, x + 280);
      maxY = Math.max(maxY, y + 140);
    }
    const pad = 48;
    const bw = Math.max(280, maxX - minX);
    const bh = Math.max(140, maxY - minY);
    const zoom = Math.max(0.55, Math.min(1.0, Math.min((vw - pad * 2) / bw, (vh - pad * 2) / bh)));
    appState.zoom = Number(zoom.toFixed(2));
    appState.pan = {
      x: Math.round((vw - bw * appState.zoom) / 2 - minX * appState.zoom),
      y: Math.round((vh - bh * appState.zoom) / 2 - minY * appState.zoom),
    };
    applyStageTransform();
  };

  document.getElementById("btn-zoom-in").addEventListener("click", () => {
    appState.zoom = Math.min(1.6, Number((appState.zoom + 0.1).toFixed(2)));
    applyStageTransform();
  });
  document.getElementById("btn-zoom-out").addEventListener("click", () => {
    appState.zoom = Math.max(0.45, Number((appState.zoom - 0.1).toFixed(2)));
    applyStageTransform();
  });
  document.getElementById("btn-fit-view").addEventListener("click", fitCanvasToCards);
  document.getElementById("btn-mode-build")?.addEventListener("click", () => {
    if (!appState._buildAutoFitted) {
      appState._buildAutoFitted = true;
      requestAnimationFrame(fitCanvasToCards);
    }
  });

  document.getElementById("import-file-input").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      await saveNow(JSON.parse(await file.text()));
      appState.selection = null;
      appState.focusedRunId = null;
      renderAll();
      showToast(t("bootstrap.imported"), "success");
    } catch (err) {
      if (err.status !== 409) showToast(t("bootstrap.importFailed", { message: err.message }), "error");
    }
    e.target.value = "";
  });

  appState.data = await fetchCanvasState();
  const renamedUntouchedCanvas = localizeUntouchedCanvasName(appState.data);
  const explicitHashMode = parseStudioModeFromHash(window.location?.hash || "");
  initStudioMode(appState.data);
  renderAll();
  if (appState.studioMode === STUDIO_MODE_BUILD) {
    appState._buildAutoFitted = true;
    requestAnimationFrame(fitCanvasToCards);
  }
  if (renamedUntouchedCanvas) scheduleSave();
  await reconnectBroker({ quiet: true });
  if (!explicitHashMode && appState.studioMode === STUDIO_MODE_BUILD && (appState.live.mappedRuns || []).length > 0) {
    setStudioMode(STUDIO_MODE_RUN, { replaceHash: true, render: true });
  }
}

bootstrap().catch((err) => {
  showToast(t("bootstrap.initFailed", { message: err.message }), "error");
});
