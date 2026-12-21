/* Topology Studio · Focus overlay and canvas rendering. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Focus & Overlay Computation ---------------- */

function getCanvasRuns() {
  if (appState.studioMode === "run" && typeof getRunModeRuns === "function") return getRunModeRuns();
  const canvasProject = getCanvasLiveProjectId(getActiveCanvas());
  return !canvasProject || canvasProject === appState.live.projectId ? appState.live.mappedRuns : [];
}

function findRunAndTask(runId, taskId) {
  const run = getCanvasRuns().find((r) => r.id === runId);
  if (!run) return { run: null, task: null };
  const task = (run.tasks || []).find((t) => t.id === taskId) || null;
  return { run, task };
}

function computeExecutionOverlay() {
  const runs = getCanvasRuns();
  const focusedRun = appState.focusedRunId ? runs.find((r) => r.id === appState.focusedRunId) : null;
  const selectedTaskInfo =
    appState.selection?.type === "task"
      ? findRunAndTask(appState.selection.runId, appState.selection.taskId)
      : { run: null, task: null };

  // Determine active scope of tasks shown as chips/overlays on the canvas
  const scopeRuns = selectedTaskInfo.run
    ? [selectedTaskInfo.run]
    : focusedRun
    ? [focusedRun]
    : runs.filter((r) => r.status !== "COMPLETED");

  const agentTasksMap = new Map(); // agentId -> [{ run, task }]
  const projectWorktreesMap = new Map(); // project entity ID -> [{ run, task }]
  const highlightedCards = new Set();

  for (const run of scopeRuns) {
    for (const task of run.tasks || []) {
      const hasActiveWorktree = task.status === "RUNNING" || LIVE_REVIEW_STATUSES.includes(task.status);
      const isLive = hasActiveWorktree || ["QUEUED", "FAILED"].includes(task.status);
      const isTargetTask = selectedTaskInfo.task && selectedTaskInfo.task.id === task.id;
      const includeChip = focusedRun || selectedTaskInfo.task ? true : isLive;

      if (includeChip && task.assignee_agent_id) {
        if (!agentTasksMap.has(task.assignee_agent_id)) agentTasksMap.set(task.assignee_agent_id, []);
        agentTasksMap.get(task.assignee_agent_id).push({ run, task });
      }
      if (task.directory_id && hasActiveWorktree && task.worktree_branch) {
        if (!projectWorktreesMap.has(task.directory_id)) projectWorktreesMap.set(task.directory_id, []);
        projectWorktreesMap.get(task.directory_id).push({ run, task });
      }

      // Highlight cards and edges for selected task, focused run, or live traffic
      const shouldTrace =
        isTargetTask ||
        (!selectedTaskInfo.task && focusedRun && run.id === focusedRun.id) ||
        (!selectedTaskInfo.task && !focusedRun && hasActiveWorktree);

      if (shouldTrace) {
        if (task.dispatcher_agent_id) highlightedCards.add(task.dispatcher_agent_id);
        if (task.assignee_agent_id) highlightedCards.add(task.assignee_agent_id);
        if (task.directory_id) highlightedCards.add(task.directory_id);
        if (task.env_id) highlightedCards.add(task.env_id);

      }
    }
  }

  const focusActive = Boolean(focusedRun || selectedTaskInfo.task);
  const focusColor = selectedTaskInfo.run?.color || focusedRun?.color || "var(--run-1)";

  return {
    focusedRun,
    selectedTaskInfo,
    focusActive,
    focusColor,
    highlightedCards,
    agentTasksMap,
    projectWorktreesMap,
  };
}

/* ---------------- Rendering ---------------- */

function renderAll({ forceInspector = false } = {}) {
  if (!appState.data) return;
  renderTopbar();
  renderBuildToolbar();
  if (typeof renderGoverningBanner === "function") renderGoverningBanner();
  if (appState.studioMode === "run") {
    if (typeof renderRunMode === "function") renderRunMode();
  } else {
    renderInventory();
    renderCanvas();
    if (forceInspector || !isEditingInspector()) {
      renderInspector();
    } else {
      const form = document.getElementById("post-merge-form");
      if (form) updatePostMergeFormAvailability(form);
      if (typeof patchProjectCodeState === "function") patchProjectCodeState();
    }
  }
  if (typeof refreshPromptEditor === "function") refreshPromptEditor();
  if (typeof renderTaskDrawer === "function") renderTaskDrawer({ force: forceInspector });
  if (appState.taskSessionOpen && typeof renderTaskSessionModal === "function") renderTaskSessionModal();
}

async function createNewCanvas() {
  const name = prompt(t("canvas.newPrompt"));
  if (!name || !name.trim()) return;
  const id = `canvas-${Date.now().toString(36)}`;
  appState.data.canvases.push({
    id,
    name: name.trim(),
    description: "",
    cards: [],
    edges: [],
  });
  appState.viewLayer = "project";
  appState.data.active_canvas_id = id;
  appState.selection = null;
  appState.focusedRunId = null;
  await saveNow();
  await refreshLiveSnapshot({ silent: true });
  renderAll({ forceInspector: true });
  showToast(t("canvas.createdToast", { name: name.trim() }), "success");
}

function closeCanvasSettingsModal() {
  document.getElementById("canvas-settings-modal")?.classList.add("hidden");
}

function renderCanvasSettingsModal() {
  const bodyEl = document.getElementById("canvas-settings-body");
  const canvas = getActiveCanvas();
  if (!bodyEl || !canvas) return;
  const hasTopologyContent =
    canvas.cards.length > 0 ||
    canvas.edges.length > 0 ||
    (appState.data.canvases || []).some((c) => (c.cards || []).length > 0 || (c.edges || []).length > 0) ||
    (appState.data.inventory?.agents || []).length > 0 ||
    (appState.data.inventory?.projects || []).length > 0 ||
    (appState.data.inventory?.envs || []).length > 0;

  bodyEl.innerHTML = `
    <div class="form-group">
      <label class="form-label" for="inp-canvas-name">${esc(t("canvas.settingsNameLabel"))}</label>
      <input id="inp-canvas-name" class="input" value="${esc(canvas.name)}" />
    </div>
    <div class="form-group">
      <label class="form-label" for="inp-canvas-desc">${esc(t("canvas.settingsDescLabel"))}</label>
      <textarea id="inp-canvas-desc" class="textarea" style="min-height:64px">${esc(canvas.description || "")}</textarea>
    </div>
    <div class="muted text-xs">${esc(t("canvas.settingsSummary", { cards: canvas.cards.length, edges: canvas.edges.length }))}</div>
    <hr style="border:none;border-top:1px solid var(--rule);margin:4px 0" />
    <div>
      <div class="form-label">${esc(t("canvas.settingsTopologyLabel"))}</div>
      <div class="action-row" style="margin-top:6px">
        <button id="btn-republish-policy" type="button" class="btn btn-secondary btn-sm" title="${esc(t("canvas.republishPolicyTitle"))}">${esc(t("canvas.republishPolicyBtn"))}</button>
        <button id="btn-export-topology" type="button" class="btn btn-secondary btn-sm">${esc(t("canvas.exportBtn"))}</button>
        <button id="btn-import-topology" type="button" class="btn btn-secondary btn-sm" title="${esc(t("canvas.importTitle"))}">${esc(t("canvas.importBtn"))}</button>
      </div>
    </div>
    ${
      hasTopologyContent
        ? `<div class="danger-zone">
            <div class="form-label">${esc(t("canvas.clearTitle"))}</div>
            <div class="muted text-xs">${esc(t("canvas.clearDesc"))}</div>
            <button id="btn-clear-topology" type="button" class="btn btn-danger btn-sm">${esc(t("canvas.clearBtn"))}</button>
          </div>`
        : ""
    }
  `;

  bindTextInput("inp-canvas-name", (v) => {
    canvas.name = v;
    if (typeof renderBuildToolbar === "function") renderBuildToolbar();
  }, { redraw: false });
  bindTextInput("inp-canvas-desc", (v) => {
    canvas.description = v;
  }, { redraw: false });
  document.getElementById("btn-republish-policy")?.addEventListener("click", republishPolicies);
  document.getElementById("btn-export-topology")?.addEventListener("click", exportTopology);
  document.getElementById("btn-import-topology")?.addEventListener("click", () => {
    document.getElementById("import-file-input")?.click();
  });
  document.getElementById("btn-clear-topology")?.addEventListener("click", async () => {
    await clearTopology();
    renderCanvasSettingsModal();
  });
}

function openCanvasSettingsModal() {
  appState.canvasDropdownOpen = false;
  renderBuildToolbar();
  const modal = document.getElementById("canvas-settings-modal");
  if (!modal) return;
  renderCanvasSettingsModal();
  modal.classList.remove("hidden");
}

/** Show a canvas (the top bar's selector, both modes). The choice is saved with the Studio state, as before. */
async function selectCanvas(targetId, { focusedRunId = null } = {}) {
  const changedCanvas = appState.data.active_canvas_id !== targetId;
  appState.canvasDropdownOpen = false;
  appState.viewLayer = "project";
  appState.data.active_canvas_id = targetId;
  if (appState.selection?.type === "task" && typeof closeTaskDrawer === "function") closeTaskDrawer({ render: false });
  appState.selection = null;
  appState.focusedRunId = focusedRunId;
  appState.live.selectedTaskDetail = null;
  renderAll({ forceInspector: true });
  if (!changedCanvas) return;
  try {
    // Looking at another canvas on a phone does not change the one other devices open.
    if (!isCanvasLayoutLocked()) await saveNow();
  } catch (err) {
    if (err.status !== 409) showToast(t("core.saveFailed", { message: err.message }), "error");
  }
  await refreshLiveSnapshot({ silent: true });
}

function renderBuildToolbar() {
  const active = getActiveCanvas();
  if (!active) return;
  const isInfra = appState.viewLayer === "infra";
  const infraStats = collectInfraHostIds();
  const envTotal = (appState.data.inventory.envs || []).length;

  const labelEl = document.getElementById("canvas-dropdown-label");
  if (labelEl) {
    // F61 ⑦: the canvas is chosen in the top bar; this menu holds what can be done with it.
    labelEl.textContent = isInfra ? t("canvas.globalInfra") : t("canvas.menuLabel");
  }
  const triggerBtn = document.getElementById("btn-canvas-dropdown");
  const menuEl = document.getElementById("canvas-dropdown-menu");
  const open = Boolean(appState.canvasDropdownOpen);
  if (triggerBtn) triggerBtn.setAttribute("aria-expanded", open ? "true" : "false");
  if (menuEl) {
    menuEl.classList.toggle("hidden", !open);
    menuEl.innerHTML = `
      ${isInfra ? `<button type="button" class="canvas-dropdown-item" id="btn-back-to-canvas" role="menuitem">
        <span>${esc(t("canvas.backToCanvas", { name: active.name || t("canvas.unnamed") }))}</span>
      </button>` : ""}
      <button type="button" class="canvas-dropdown-item ${isInfra ? "active" : ""}" id="btn-tab-infra" role="menuitem">
        <span>${esc(t("canvas.globalInfra"))}</span>
        <span class="canvas-dropdown-item-meta">${esc(t("canvas.infraMeta", { nodes: infraStats.length, envs: envTotal }))}</span>
      </button>
      <button type="button" class="canvas-dropdown-item" id="btn-new-canvas" role="menuitem">
        <span>${esc(t("canvas.newCanvasBtn"))}</span>
      </button>
      <button type="button" class="canvas-dropdown-item" id="btn-copy-canvas" role="menuitem" ${isInfra ? "disabled" : ""}>
        <span>${esc(t("canvasSetup.copyMenu"))}</span>
      </button>
      <button type="button" class="canvas-dropdown-item" id="btn-delete-canvas" role="menuitem" ${isInfra ? "disabled" : ""}>
        <span>${esc(t("canvasSetup.deleteMenu"))}</span>
      </button>
      <button type="button" class="canvas-dropdown-item" id="btn-canvas-settings" role="menuitem">
        <span>${esc(t("canvas.settingsBtn"))}</span>
      </button>
    `;

    document.getElementById("btn-back-to-canvas")?.addEventListener("click", () => selectCanvas(active.id));

    document.getElementById("btn-tab-infra")?.addEventListener("click", async () => {
      appState.canvasDropdownOpen = false;
      appState.viewLayer = "infra";
      appState.selection = null;
      appState.focusedRunId = null;
      renderAll({ forceInspector: true });
      await refreshNodeHubData({ silent: true });
      renderAll({ forceInspector: true });
    });

    document.getElementById("btn-new-canvas")?.addEventListener("click", async () => {
      appState.canvasDropdownOpen = false;
      renderBuildToolbar();
      await createNewCanvas();
    });

    document.getElementById("btn-copy-canvas")?.addEventListener("click", async () => {
      appState.canvasDropdownOpen = false;
      renderBuildToolbar();
      await openCopyCanvasModal();
    });

    document.getElementById("btn-delete-canvas")?.addEventListener("click", async () => {
      appState.canvasDropdownOpen = false;
      renderBuildToolbar();
      await deleteActiveCanvas();
    });

    document.getElementById("btn-canvas-settings")?.addEventListener("click", () => {
      openCanvasSettingsModal();
    });
  }

  const leftSidebarEl = document.getElementById("sidebar-left");
  if (leftSidebarEl) leftSidebarEl.classList.toggle("hidden", isInfra);
  const infraFloatEl = document.getElementById("infra-floating-bar");
  if (infraFloatEl) infraFloatEl.classList.toggle("hidden", !isInfra);
  const hintEl = document.getElementById("canvas-hint");
  if (hintEl) {
    hintEl.textContent = isInfra ? t("canvas.infraHint") : t("build.canvasHint");
  }

  const placedAgentIds = new Set(active.cards.filter((card) => card.kind === "agent").map((card) => card.entity_id));
  let oldFileCount = 0;
  for (const ag of appState.data.inventory.agents || []) {
    if (placedAgentIds.has(ag.id) && agentHasOldInstructionFile(ag)) oldFileCount += 1;
  }
  const syncBanner = document.getElementById("sync-prompt-banner");
  const syncBannerText = document.getElementById("sync-prompt-banner-text");
  if (syncBanner) {
    syncBanner.classList.toggle("hidden", oldFileCount === 0);
  }
  if (syncBannerText && oldFileCount > 0) {
    syncBannerText.textContent = t("canvas.oldFilesBannerCount", { count: oldFileCount });
  }
}

function renderTailscaleBanner() {
  const status = appState.live.tailscale;
  const banner = document.getElementById("tailscale-banner");
  if (!banner) return;
  const show = status?.state === "offline" || status?.state === "unavailable";
  banner.classList.toggle("hidden", !show);
  if (!show) return;

  const message = status.state === "offline" ? t("canvas.tailscaleOfflineBanner") : t("canvas.tailscaleUnavailableBanner");
  const hint = status.restart_hint === "sudo systemctl restart tailscaled"
    ? t("canvas.tailscaleRestartCommand", { command: status.restart_hint })
    : t("canvas.tailscaleRestartClient");
  const bannerText = document.getElementById("tailscale-banner-text");
  if (bannerText) {
    const text = [message, status.detail, hint].filter(Boolean).join(" ");
    if (bannerText.textContent !== text) bannerText.textContent = text;
  }
}

function renderBrokerConnPopover() {
  const pop = document.getElementById("broker-conn-popover");
  const connBtn = document.getElementById("broker-conn");
  if (!pop) return;
  const open = Boolean(appState.brokerPopoverOpen && appState.live.connected);
  pop.classList.toggle("hidden", !open);
  if (connBtn) connBtn.setAttribute("aria-expanded", open ? "true" : "false");
  if (!open) return;

  const nodes = appState.live.workerNodes || [];
  const workers = appState.live.workers || [];
  const onlineNodes = nodes.filter((n) => n.node_status === "ONLINE").length;
  const onlineWorkers = workers.filter((w) => w.health !== "OFFLINE").length;
  const tailscaleState = {
    online: t("canvas.tailscaleOnline"),
    offline: t("canvas.tailscaleOffline"),
    unavailable: t("canvas.tailscaleUnavailable"),
    not_installed: t("canvas.tailscaleNotInstalled"),
  }[appState.live.tailscale?.state];
  pop.innerHTML = `
    <div class="broker-conn-popover-head">
      <div><div style="font-weight:700;font-size:13px">${esc(t("canvas.popoverTitle"))}</div><div class="muted text-xs">${esc(appState.live.brokerUrl || t("canvas.popoverConnectedFallback"))}</div></div>
      <div style="display:flex;gap:6px">
        <button id="btn-popover-refresh" type="button" class="btn btn-secondary btn-xs">${esc(t("run.refreshBtn"))}</button>
        <button id="btn-popover-node-hub" type="button" class="btn btn-secondary btn-xs">${esc(t("nodeHub.title"))}</button>
      </div>
    </div>
    ${tailscaleState ? `<div class="broker-conn-popover-row"><span>${esc(t("canvas.tailscaleLabel"))}</span><span>${esc(tailscaleState)}</span></div>` : ""}
    <div>
      <div class="form-label" style="margin-bottom:4px">${esc(t("canvas.popoverMachinesHead", { online: onlineNodes, total: nodes.length }))}</div>
      <div class="broker-conn-popover-list">${
        nodes.length
          ? nodes.map((n) => `<div class="broker-conn-popover-row"><span>${esc(n.node_id || "-")}</span><span class="pill tag-status-${esc(NODE_STATUS_META[n.node_status]?.cls || "UNKNOWN")}">${esc(nodeStatusText(n.node_status))}</span></div>`).join("")
          : `<div class="muted text-xs">${esc(t("canvas.popoverNoMachines"))}</div>`
      }</div>
    </div>
    <div>
      <div class="form-label" style="margin-bottom:4px">${esc(t("canvas.popoverAgentsHead", { online: onlineWorkers, total: workers.length }))}</div>
      <div class="broker-conn-popover-list">${
        workers.length
          ? workers.map((w) => `<div class="broker-conn-popover-row"><div style="min-width:0"><div style="font-weight:600">${esc(w.agent_id)}</div><div class="muted text-xs">${esc(w.executor_type || "")}${w.node_id ? ` · ${esc(w.node_id)}` : ""}</div></div><span class="pill tag-status-${esc(HEALTH_META[w.health]?.cls || "UNKNOWN")}">${esc(healthText(w.health))}</span></div>`).join("")
          : `<div class="muted text-xs">${esc(t("canvas.popoverNoAgents"))}</div>`
      }</div>
    </div>`;
  document.getElementById("btn-popover-refresh")?.addEventListener("click", () => reconnectBroker({ quiet: true }));
  document.getElementById("btn-popover-node-hub")?.addEventListener("click", () => {
    appState.brokerPopoverOpen = false;
    renderBrokerConnPopover();
    openNodeHub();
  });
}

function toggleBrokerConnPopover() {
  if (!appState.live.connected) {
    reconnectBroker();
    return;
  }
  appState.brokerPopoverOpen = !appState.brokerPopoverOpen;
  renderBrokerConnPopover();
}

function renderTopbar() {
  if (typeof applyStudioModeDom === "function") applyStudioModeDom(appState.studioMode);
  // F61 ⑦: one canvas selector for both modes; the project selector shows only for a canvas with several projects.
  const active = getActiveCanvas();
  const canvasSelect = document.getElementById("topbar-canvas");
  // Options are rebuilt only when they change, so a refresh never closes a list the operator has open.
  const fillSelect = (select, options, selectedValue) => {
    const key = JSON.stringify([options, selectedValue]);
    if (select.dataset.optionsKey === key) return;
    select.dataset.optionsKey = key;
    select.replaceChildren(...options.map(([value, text]) => new Option(text, value, false, value === selectedValue)));
  };
  const allCanvases = appState.data?.canvases || [];
  if (canvasSelect) fillSelect(canvasSelect, allCanvases.map((c) => [c.id, canvasOptionLabel(c)]), active?.id);
  document.getElementById("topbar-canvas-field")?.classList.toggle("hidden", appState.studioMode === "run" && allCanvases.length < 2);
  const projectSelect = document.getElementById("live-run-project");
  const canvasProjects = [...getCanvasProjects(active).entries()];
  const activeProjectId = getCanvasLiveProjectId(active) || null;
  if (projectSelect) {
    fillSelect(projectSelect, canvasProjects.map(([projectId, name]) => [projectId, name || projectId]), activeProjectId);
    document.getElementById("topbar-project-field")?.classList.toggle("hidden", canvasProjects.length < 2);
  }
  const newRunBtn = document.getElementById("btn-new-run");
  if (newRunBtn) {
    // Work starts under the project's governing canvas: the Broker refuses a run from any other canvas of it.
    const governing = activeProjectId ? projectGoverningOn(activeProjectId, active?.id) : null;
    const blocked = Boolean(governing) && governing.status !== "governing";
    newRunBtn.disabled = !activeProjectId || !appState.live.connected || blocked;
    newRunBtn.title = blocked ? governingNoticeText(governing) : "";
  }

  const connEl = document.getElementById("broker-conn");
  const connLabelEl = document.getElementById("broker-conn-label");
  if (connEl && connLabelEl) {
    const connected = appState.live.connected;
    connEl.classList.toggle("is-online", connected);
    connEl.classList.toggle("is-offline", !connected);
    if (connected) {
      const onlineNodes = (appState.live.workerNodes || []).filter((n) => n.node_status === "ONLINE").length;
      const onlineWorkers = (appState.live.workers || []).filter((w) => w.health !== "OFFLINE").length;
      connLabelEl.textContent = t("canvas.onlineSummary", { nodes: onlineNodes, agents: onlineWorkers });
      connEl.title = t("canvas.brokerTitle", { url: appState.live.brokerUrl || "" });
    } else {
      connLabelEl.textContent = appState.live.reason ? t("canvas.brokerOfflineReconnect") : t("topbar.connectingBroker");
      connEl.title = t("canvas.brokerOfflineTitle", { reason: appState.live.reason || t("canvas.brokerConnectingReason") });
    }
  }
  renderTailscaleBanner();
  renderBrokerConnPopover();
  if (typeof renderTopbarInboxBadge === "function") renderTopbarInboxBadge();

  const circuitBanner = document.getElementById("circuit-banner");
  if (circuitBanner) {
    const snap = appState.live.snapshot;
    const pausedRun = (appState.live.mappedRuns || []).find((r) => ["PAUSED_CIRCUIT_OPEN", "PAUSED_ENVIRONMENT"].includes(r.raw_status));
    const showCircuit = Boolean(appState.live.connected) && (snap?.circuit_state === "OPEN" || Boolean(pausedRun));
    circuitBanner.classList.toggle("hidden", !showCircuit);
    if (showCircuit) {
      document.getElementById("circuit-project-label").textContent = `${appState.live.projectId || ""} / ${pausedRun?.code || ""}`;
      document.getElementById("circuit-reason").textContent =
        runPauseReasonText(pausedRun?.paused_reason) || t("canvas.consecutiveFailures", { count: snap?.consecutive_failures ?? "-" });
    }
  }
}

function renderInventory() {
  // F37 Step 5: the left palette holds the add buttons and the edge legend, and, only when there is one, the list
  // of projects that are on no canvas or archived.
  if (typeof renderProjectShelf === "function") renderProjectShelf();
}

const CARD_PLACE_GAP_X = 120;
const CARD_PLACE_GAP_Y = 80;

function placeCardOnCanvas(canvas, entityId, kind) {
  const card = { entity_id: entityId, kind, x: 10, y: 10, canvas_prompt_override: "" };
  canvas.cards.push(card);
  appState.viewLayer = "project";
  // Card heights depend on their contents. Measure the new card and its neighbours before positioning it.
  renderCanvas();
  const geometry = getCardGeometryMap();
  const { w, h } = geometry.get(entityId);
  geometry.delete(entityId);
  const kindById = new Map(canvas.cards.map((c) => [c.entity_id, c.kind]));
  const occupied = [...geometry.entries()].map(([id, rect]) => ({
    ...rect,
    kind: kindById.get(id) || "agent",
  }));

  // The viewport is already sized between the inventory and the inspector.
  const viewport = document.getElementById("canvas-viewport");
  const { pan, zoom } = appState;
  const margin = Math.min(12, viewport.clientWidth / 4, viewport.clientHeight / 4);
  const step = 20;
  const left = Math.max(10, Math.ceil((margin - pan.x) / zoom));
  const top = Math.max(10, Math.ceil((margin - pan.y) / zoom));
  const right = (viewport.clientWidth - margin - pan.x) / zoom;
  const bottom = (viewport.clientHeight - margin - pan.y) / zoom;

  const snapFrom = (val, base) => base + Math.ceil(Math.max(0, val - base) / step) * step;
  const hasOverlap = (x, y) =>
    occupied.some(
      (other) =>
        x < other.x + other.w + CARD_PLACE_GAP_X &&
        x + w + CARD_PLACE_GAP_X > other.x &&
        y < other.y + other.h + CARD_PLACE_GAP_Y &&
        y + h + CARD_PLACE_GAP_Y > other.y
    );

  const tryColumn = (colX, startY) => {
    if (colX < left || colX + w > right) return null;
    for (let y = Math.max(top, startY); y + h <= bottom; y += step) {
      if (!hasOverlap(colX, y)) return { x: colX, y };
    }
    return null;
  };

  const existingAgents = occupied.filter((o) => o.kind === "agent");
  const existingProjects = occupied.filter((o) => o.kind === "project");
  const rightColBaseX = existingProjects.length
    ? Math.min(...existingProjects.map((p) => p.x))
    : existingAgents.length
    ? snapFrom(Math.max(...existingAgents.map((a) => a.x + a.w)) + CARD_PLACE_GAP_X, left)
    : snapFrom(left + w + CARD_PLACE_GAP_X, left);

  let preferredPos = null;
  if (kind === "agent") {
    const agentColX = existingAgents.length ? Math.min(...existingAgents.map((a) => a.x)) : left;
    preferredPos = tryColumn(agentColX, top);
  } else if (kind === "project") {
    preferredPos = tryColumn(rightColBaseX, top);
  } else if (kind === "env") {
    const envStartY = existingProjects.length
      ? snapFrom(Math.max(...existingProjects.map((p) => p.y + p.h)) + CARD_PLACE_GAP_Y, top)
      : snapFrom(top + h + CARD_PLACE_GAP_Y, top);
    preferredPos = tryColumn(rightColBaseX, envStartY);
    if (!preferredPos && !existingProjects.length) {
      preferredPos = tryColumn(rightColBaseX, top);
    }
  }

  if (preferredPos) {
    Object.assign(card, preferredPos);
    return;
  }

  for (let y = top; y + h <= bottom; y += step) {
    for (let x = left; x + w <= right; x += step) {
      if (!hasOverlap(x, y)) {
        Object.assign(card, { x, y });
        return;
      }
    }
  }

  // When the visible grid is full, extend the layout and bring the new card into view.
  const nextX = occupied.reduce((x, other) => Math.max(x, other.x + other.w + CARD_PLACE_GAP_X), left);
  card.x = left + Math.ceil((nextX - left) / step) * step;
  card.y = top;
  const fitZoom = Math.min((viewport.clientWidth - 2 * margin) / w, (viewport.clientHeight - 2 * margin) / h);
  if (fitZoom > 0) appState.zoom = Math.min(zoom, fitZoom);
  pan.x = margin - card.x * appState.zoom;
  pan.y = margin - card.y * appState.zoom;
}

function applyStageTransform() {
  const stage = document.getElementById("canvas-stage");
  stage.style.transform = `translate(${appState.pan.x}px, ${appState.pan.y}px) scale(${appState.zoom})`;
  document.getElementById("zoom-label").textContent = `${Math.round(appState.zoom * 100)}%`;
}
