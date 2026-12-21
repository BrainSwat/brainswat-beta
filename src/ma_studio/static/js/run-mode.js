/* Topology Studio · Run mode 3-column shell (run list, run detail + list/DAG switch, task detail). Classic script sharing the global scope; loaded before bootstrap.js. */

let _runMoreMenuOutsideBound = false;

/** F61 ⑦: run mode shows the selected canvas's project (the one picked in the top bar when it has several). */
function getRunModeProjectId() {
  return (typeof getCanvasLiveProjectId === "function" ? getCanvasLiveProjectId(getActiveCanvas()) : null) || null;
}

function getRunModeRuns() {
  const targetPid = getRunModeProjectId();
  if (targetPid && appState.live.projectId && appState.live.projectId !== targetPid) return [];
  return appState.live.mappedRuns || [];
}

function isFinishedRun(run) {
  return Boolean(run && (run.archived_at || run.status === "COMPLETED" || run.status === "ABORTED"));
}

function computeRunTaskSegments(tasks) {
  const list = Array.isArray(tasks) ? tasks : [];
  let accepted = 0;
  let active = 0;
  for (const t of list) {
    if (t.status === "ACCEPTED") accepted += 1;
    else if (["RUNNING", "MERGE_VERIFYING", "IN_REVIEW", "NEEDS_DECISION", "MERGE_CONFLICT"].includes(t.status)) active += 1;
  }
  return { total: list.length, accepted, active, rest: Math.max(0, list.length - accepted - active) };
}

function formatElapsedHuman(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  if (s < 60) return t("run.elapsedSec", { s });
  const mins = Math.floor(s / 60);
  if (mins < 60) return t("run.elapsedMin", { m: mins });
  const hours = Math.floor(mins / 60);
  if (hours < 24) return mins % 60 ? t("run.elapsedHourMin", { h: hours, m: mins % 60 }) : t("run.elapsedHour", { h: hours });
  const days = Math.floor(hours / 24);
  return hours % 24 ? t("run.elapsedDayHour", { d: days, h: hours % 24 }) : t("run.elapsedDay", { d: days });
}

function formatRunTimeMeta(run, now = new Date()) {
  if (!run?.started_at) return "";
  const startMs = Date.parse(run.started_at);
  if (Number.isNaN(startMs)) return "";
  const startLabel = typeof formatWaitingLocalTime === "function" ? formatWaitingLocalTime(run.started_at, now) : "";
  const parsedFinish = run.finished_at ? Date.parse(run.finished_at) : NaN;
  const endMs = Number.isFinite(parsedFinish) ? parsedFinish : (now instanceof Date ? now.getTime() : Date.now());
  const dur = formatElapsedHuman((endMs - startMs) / 1000);
  const elapsed = Number.isFinite(parsedFinish) ? t("run.timeTook", { elapsed: dur }) : t("run.timeElapsed", { elapsed: dur });
  const deadline = run.deadline_at && startLabel ? t("run.timeDeadline", { time: formatWaitingLocalTime(run.deadline_at, now) }) : "";
  return [startLabel ? t("run.timeStartedAt", { start: startLabel, elapsed }) : elapsed, deadline].filter(Boolean).join(" · ");
}

function resolveActiveRunForRunMode(runs) {
  const list = Array.isArray(runs) ? runs : [];
  if (appState.focusedRunId) {
    const focused = list.find((r) => r.id === appState.focusedRunId);
    if (focused) return focused;
  }
  return list.find((r) => !isFinishedRun(r)) || (appState.runMode?.completedExpanded ? list[0] || null : null);
}

function renderRunListItemHtml(run, isSelected) {
  const seg = computeRunTaskSegments(run.tasks);
  const aPct = seg.total ? (seg.accepted / seg.total) * 100 : 0;
  const mPct = seg.total ? (seg.active / seg.total) * 100 : 0;
  const rPct = seg.total ? Math.max(0, 100 - aPct - mPct) : 0;
  const countText = seg.total > 0 ? t("run.countDone", { accepted: seg.accepted, total: seg.total }) : t("run.noTasks");
  const closingFailed = run.raw_status === "ACTIVE" && run.closing_check?.status === "FAILED" && !run.closing_check.finished_by;
  const extraTag = run.archived_at
    ? t("run.archived")
    : closingFailed
    ? t("run.closingFailedTag")
    : ["PAUSED_CIRCUIT_OPEN", "PAUSED_ENVIRONMENT", "VERIFYING"].includes(run.raw_status) || run.status === "COMPLETED" || run.status === "ABORTED"
    ? statusText(run.raw_status || run.status)
    : "";
  return `
    <button type="button" class="run-list-item ${isSelected ? "selected" : ""} ${run.archived_at ? "is-archived" : ""}" data-run-list-id="${esc(run.id)}" title="${esc(run.goal || run.title)}">
      <div class="run-list-item-head">
        <span class="run-list-item-title">${esc(run.title)}</span>
        ${extraTag ? `<span class="pill">${esc(extraTag)}</span>` : ""}
      </div>
      <div class="run-seg-bar" aria-label="${esc(countText)}">
        ${seg.accepted > 0 ? `<div class="run-seg-accepted" style="width:${aPct.toFixed(2)}%"></div>` : ""}
        ${seg.active > 0 ? `<div class="run-seg-active" style="width:${mPct.toFixed(2)}%"></div>` : ""}
        ${seg.rest > 0 ? `<div class="run-seg-rest" style="width:${rPct.toFixed(2)}%"></div>` : ""}
      </div>
      <div class="run-list-item-meta"><span>${esc(countText)}</span><span class="muted">${esc(run.code)}</span></div>
    </button>`;
}

function renderRunListPane(runs, activeRun) {
  const listEl = document.getElementById("run-list-body");
  if (!listEl) return;
  const openRuns = runs.filter((r) => !isFinishedRun(r));
  const finishedRuns = runs.filter(isFinishedRun);
  const expanded = Boolean(appState.runMode?.completedExpanded);

  let html = openRuns.length
    ? openRuns.map((r) => renderRunListItemHtml(r, activeRun?.id === r.id)).join("")
    : finishedRuns.length === 0
    ? `<div class="muted text-xs" style="padding:8px 4px">${esc(appState.live.connected ? t("run.listEmptyConnected") : t("run.listEmptyOffline"))}</div>`
    : "";

  if (finishedRuns.length > 0 || (appState.live.connected && !appState.live.includeArchived)) {
    const label = finishedRuns.length > 0
      ? t("run.completedCount", { count: finishedRuns.length })
      : expanded
      ? t("run.completedCount", { count: 0 })
      : t("run.viewCompletedArchived");
    html += `
      <div class="run-completed-section">
        <button id="btn-toggle-completed-runs" type="button" class="run-completed-toggle" aria-expanded="${expanded ? "true" : "false"}">
          <span>${expanded ? "▾" : "▸"} ${esc(label)}</span>
        </button>
        ${
          expanded
            ? finishedRuns.length
              ? finishedRuns.map((r) => renderRunListItemHtml(r, activeRun?.id === r.id)).join("")
              : `<div class="muted text-xs" style="padding:2px 8px">${esc(t("run.noCompletedRuns"))}</div>`
            : ""
        }
      </div>`;
  }

  listEl.innerHTML = html;
  listEl.querySelectorAll("[data-run-list-id]").forEach((btn) => {
    btn.addEventListener("click", () => {
      appState.focusedRunId = btn.dataset.runListId;
      appState.runMode.moreMenuOpen = false;
      if (appState.selection?.type === "task" && appState.selection.runId !== appState.focusedRunId) {
        if (typeof closeTaskDrawer === "function") closeTaskDrawer({ render: false });
        else appState.selection = null;
      }
      renderAll({ forceInspector: true });
    });
  });

  document.getElementById("btn-toggle-completed-runs")?.addEventListener("click", async () => {
    appState.runMode.completedExpanded = !appState.runMode.completedExpanded;
    const wantArchived = Boolean(appState.runMode.completedExpanded);
    if (appState.live.includeArchived !== wantArchived) {
      appState.live.includeArchived = wantArchived;
      if (typeof refreshLiveSnapshot === "function") {
        await refreshLiveSnapshot({ silent: true });
        return;
      }
    }
    renderRunMode({ forceTaskInspector: false });
  });
}

/** B100 ②: the run's closing check (full verification of the integration head), as the Broker reports it. */
function runClosingCheckHtml(run, tasks, { readOnly = false } = {}) {
  const check = run.closing_check;
  if (!check) return "";
  const commit = String(check.commit || "").slice(0, 10);
  const status = run.raw_status || run.status;
  const warnStyle = "border-color:var(--warn-line);background:var(--warn-bg);color:var(--warn-ink)";
  if (check.status === "RUNNING") {
    if (status !== "VERIFYING") return "";
    return `<div class="info-card text-xs">${esc(t("run.closingRunning", { node: check.node_id || "—", commit }))}</div>`;
  }
  if (check.status === "PASSED") {
    return `<div class="info-card text-xs">${esc(t("run.closingPassed", { commit }))}</div>`;
  }
  if (check.status === "ERROR") {
    return `<div class="info-card text-xs" style="${warnStyle}">${esc(t("run.closingError", { summary: check.summary || "—" }))}</div>`;
  }
  if (check.status !== "FAILED") return "";
  if (check.finished_by) {
    return `<div class="info-card text-xs" style="${warnStyle}">${esc(t("run.closingFinished", { actor: check.finished_by, reason: check.reason || "—" }))}</div>`;
  }
  const names = (check.failed_checks || []).map((item) => item.name).filter(Boolean).join(", ") || "—";
  const settled = tasks.every((tk) => LIVE_TERMINAL_TASK_STATUSES.includes(tk.raw_status || tk.status));
  const canFinish = run._live && settled && ["ACTIVE", "PAUSED_CIRCUIT_OPEN"].includes(status);
  return `<div class="dag-approval-banner" style="${warnStyle}">
      <span><strong>${esc(t("run.closingFailed", { commit, names }))}</strong> ${esc(t("run.closingFailedHint"))}</span>
      ${canFinish ? `<div class="dag-approval-banner-actions"><button type="button" class="btn btn-secondary btn-xs" data-finish-run="${esc(run.id)}"${readOnly ? " disabled" : ""}>${esc(t("run.finishBtn"))}</button></div>` : ""}
    </div>`;
}

function renderRunDetailPane(runs, activeRun, opts = {}) {
  const bodyEl = document.getElementById("run-detail-body");
  if (!bodyEl) return;
  const readOnly = Boolean(opts.readOnly);
  const disabledAttr = readOnly ? " disabled" : "";
  const hasProjects = (appState.live.projects || []).length > 0 || Boolean(getRunModeProjectId());

  if (!hasProjects) {
    bodyEl.innerHTML = `
      <div class="run-empty-state">
        <div class="run-empty-title">${esc(t("run.noProjectTitle"))}</div>
        <div class="run-empty-desc">${esc(t("run.noProjectDesc"))}</div>
        <button id="btn-empty-go-build" type="button" class="btn btn-primary">${esc(t("run.goBuildBtn"))}</button>
      </div>`;
    document.getElementById("btn-empty-go-build")?.addEventListener("click", () => typeof setStudioMode === "function" && setStudioMode("build"));
    return;
  }

  if (runs.length === 0 || !activeRun) {
    const title = runs.length === 0 ? t("run.noRunsTitle") : t("run.noActiveRunsTitle");
    const desc = runs.length === 0 ? t("run.noRunsDesc") : t("run.noActiveRunsDesc");
    bodyEl.innerHTML = `
      <div class="run-empty-state">
        <div class="run-empty-title">${esc(title)}</div>
        <div class="run-empty-desc">${esc(desc)}</div>
        <button id="btn-empty-new-run" type="button" class="btn btn-primary" ${!appState.live.connected ? "disabled" : ""}>${esc(t("topbar.newRun"))}</button>
      </div>`;
    document.getElementById("btn-empty-new-run")?.addEventListener("click", () => typeof openDispatchModal === "function" && openDispatchModal());
    return;
  }

  const invMap = getAllInventoryMap();
  const tasks = activeRun.tasks || [];
  const ownerMeta = getRunOwnerMeta(activeRun);
  const autonomyMeta = RUN_AUTONOMY_META[activeRun.autonomy] || null;
  const timeMeta = formatRunTimeMeta(activeRun);
  const detailView = opts.defaultView === "dag" || opts.defaultView === "list"
    ? opts.defaultView
    : (appState.runMode?.detailView === "dag" ? "dag" : "list");
  const moreOpen = Boolean(appState.runMode?.moreMenuOpen);

  const metaParts = [
    ownerMeta.ownerLabel,
    ownerMeta.ownerBrainId && ownerMeta.statusLabel ? ownerMeta.statusLabel : "",
    autonomyMeta ? t("run.autonomyMeta", { label: autonomyMeta.label }) : "",
    timeMeta,
  ].filter(Boolean);

  const menuItems = [];
  if (isLiveRunOpen(activeRun)) menuItems.push(`<button type="button" class="run-more-menu-item" data-run-menu="dispatch" role="menuitem"${disabledAttr}>${esc(t("run.menuDispatch"))}</button>`);
  if (activeRun._live && !ownerMeta.ownerBrainId && isLiveRunOpen(activeRun)) menuItems.push(`<button type="button" class="run-more-menu-item" data-run-menu="handoff" role="menuitem"${disabledAttr}>${esc(t("run.menuHandoff"))}</button>`);
  // In the chat run center the overview sits inside the run's conversation, which is the Brain chat (docs/14 §6).
  const inConversation = typeof renderChatCenter === "function";
  if (ownerMeta.ownerBrainId && !inConversation) menuItems.push(`<button type="button" class="run-more-menu-item" data-run-menu="brain-chat" role="menuitem">${esc(t("run.menuBrainChat"))}</button>`);
  if (activeRun._live) {
    menuItems.push(`<div class="run-more-menu-field"><span class="text-xs muted">${esc(t("run.menuAutonomy"))}</span>${runAutonomySelectHtml(activeRun)}</div>`);
    if (activeRun.archived_at) menuItems.push(`<button type="button" class="run-more-menu-item" data-run-menu="unarchive" role="menuitem"${disabledAttr}>${esc(t("run.menuUnarchive"))}</button>`);
    else if (isLiveRunOpen(activeRun)) menuItems.push(`<button type="button" class="run-more-menu-item is-danger" data-run-menu="cancel" role="menuitem"${disabledAttr}>${esc(t("run.menuCancel"))}</button>`);
    else if (LIVE_ARCHIVABLE_RUN_STATUSES.includes(activeRun.raw_status)) menuItems.push(`<button type="button" class="run-more-menu-item" data-run-menu="archive" role="menuitem"${disabledAttr}>${esc(t("run.menuArchive"))}</button>`);
  }

  const pendingApproval = tasks.filter((tk) => (tk.raw_status || tk.status) === "AWAITING_APPROVAL");
  const approvalHtml = pendingApproval.length
    ? `<div class="dag-approval-banner">
        <span>🔒 <strong>${esc(t("run.approvalTitle"))}</strong>${esc(t("run.approvalCount", { count: pendingApproval.length }))}</span>
        <div class="dag-approval-banner-actions">
          <button type="button" class="btn btn-success btn-xs" data-approve-dag="${esc(activeRun.id)}"${disabledAttr}>${esc(t("run.approveBtn"))}</button>
          <button type="button" class="btn btn-secondary btn-xs" data-reject-dag="${esc(activeRun.id)}"${disabledAttr}>${esc(t("run.rejectDagBtn"))}</button>
        </div>
      </div>`
    : "";

  const closingHtml = runClosingCheckHtml(activeRun, tasks, { readOnly });

  const tasksById = new Map(tasks.map((tk) => [tk.id, tk]));
  const tasksHtml = detailView === "dag"
    ? `<div id="run-dag-container" class="run-dag-container"></div>`
    : tasks.length === 0
    ? `<div class="muted text-xs" style="padding:12px 4px">${esc(isLiveRunOpen(activeRun) ? t("run.emptyTasksOpen") : t("run.emptyTasksClosed"))}</div>`
    : `<div class="run-task-list">${tasks.map((tk) => {
        const rawStatus = tk.raw_status || tk.status;
        const mergeCheck = rawStatus === "MERGE_VERIFYING" && typeof projectMergeChecks === "function"
          ? projectMergeChecks(appState.live.projectId)?.active?.find((item) => item.task_id === tk.id && item.run_id === activeRun.id) || null
          : null;
        const statusInfo = typeof taskStatusLine === "function"
          ? taskStatusLine(tk, { tasksById, mergeCheck, invMap })
          : { phase: "—", text: statusText(rawStatus), tone: "neutral" };
        const hasWaiting = Boolean(tk.waiting && (rawStatus === "QUEUED" || rawStatus === "BLOCKED_DEPS" || rawStatus === "PENDING_DEPS"));
        const agentId = tk.target_agent || tk.assignee_agent_id || "";
        const agentObj = invMap.get(tk.assignee_agent_id) || invMap.get(tk.target_agent) || null;
        const agentName = agentObj?.name || agentId || t("run.unassigned");
        const agentIcon = agentId && typeof agentIconForAgent === "function" ? agentIconForAgent(agentObj || agentId) : "";
        const isSel = appState.selection?.type === "task" && appState.selection.runId === activeRun.id && appState.selection.taskId === tk.id;
        const phaseLabel = statusInfo.phase && statusInfo.phase !== "—" ? statusInfo.phase : statusText(rawStatus);
        return `
          <button type="button" class="run-task-row ${isSel ? "selected" : ""} ${tk.archived_at ? "is-archived" : ""}" data-run-task-run="${esc(activeRun.id)}" data-run-task-id="${esc(tk.id)}">
            <div class="run-task-row-main">
              <span class="task-status-dot ts-dot-${esc(tk.status)}" aria-hidden="true"></span>
              <span class="run-task-row-title">${esc(tk.title)}</span>
              ${explorePillHtml(tk)}
              ${taskEffortPillHtml(tk)}
              <span class="run-task-row-assignee">${agentIcon}${esc(agentName)}</span>
              <span class="pill pill-tone-${esc(statusInfo.tone)}" title="${esc(rawStatus)}">${esc(phaseLabel)}</span>
            </div>
            <div class="run-task-status-line tone-${esc(statusInfo.tone)}">${
              hasWaiting
                ? `<span class="pill pill-waiting" title="${esc(statusInfo.text)}">${esc(statusInfo.text)}</span>`
                : esc(statusInfo.text)
            }</div>
          </button>`;
      }).join("")}</div>`;

  const hideTitle = Boolean(opts.hideTitle);
  bodyEl.innerHTML = `
    <div class="run-detail-header">
      <div class="run-detail-title-row">
        <div class="run-detail-title-group">
          ${hideTitle ? "" : `<h1 class="run-detail-title">${esc(activeRun.title)}</h1>`}
          ${activeRun.raw_status && activeRun.raw_status !== "ACTIVE" ? statusPill(activeRun.raw_status) : ""}
          ${activeRun.archived_at ? `<span class="pill">${esc(t("run.archived"))}</span>` : ""}
        </div>
        <div class="run-detail-actions">
          ${ownerMeta.ownerBrainId && !inConversation ? `<button id="btn-run-brain-chat" type="button" class="btn btn-secondary btn-xs">${esc(t("run.menuBrainChat"))}</button>` : ""}
          <div class="run-more-menu-wrap">
            <button id="btn-run-more-menu" type="button" class="btn btn-secondary btn-xs run-more-btn" aria-haspopup="menu" aria-expanded="${moreOpen ? "true" : "false"}" title="${esc(t("run.moreActionsTitle"))}">···</button>
            <div id="run-more-menu" class="run-more-menu ${moreOpen ? "" : "hidden"}" role="menu">${menuItems.join("")}</div>
          </div>
        </div>
      </div>
      <div class="run-detail-meta"><span>${ownerMeta.ownerBrainId && typeof agentIconForAgent === "function" ? agentIconForAgent(ownerMeta.ownerBrainId) : ""}${esc(metaParts.join(" · "))}</span>${usagePillHtml(activeRun.usage)}${usagePillHtml(activeRun.brain_usage, t("core.brainUsageLabel"))}</div>
    </div>
    ${ownerMeta.pendingPlanDisconnectedHint ? `<div class="info-card text-xs" style="border-color:var(--warn-line);background:var(--warn-bg);color:var(--warn-ink)">${esc(ownerMeta.pendingPlanDisconnectedHint)}</div>` : ""}
    ${approvalHtml}
    ${closingHtml}
    <div class="run-view-bar">
      <div class="run-view-switch" role="group" aria-label="${esc(t("run.viewSwitchAria"))}">
        <button id="btn-run-view-list" type="button" class="run-view-btn ${detailView === "list" ? "active" : ""}" aria-pressed="${detailView === "list" ? "true" : "false"}">${esc(t("run.viewList"))}</button>
        <button id="btn-run-view-dag" type="button" class="run-view-btn ${detailView === "dag" ? "active" : ""}" aria-pressed="${detailView === "dag" ? "true" : "false"}">${esc(t("run.viewDag"))}</button>
      </div>
      <span class="muted text-xs">${esc(t("run.taskCount", { count: tasks.length }))}</span>
    </div>
    ${tasksHtml}`;

  if (detailView === "dag") {
    const dagContainer = document.getElementById("run-dag-container");
    if (dagContainer && typeof renderRunDagInto === "function") {
      renderRunDagInto(activeRun, dagContainer, invMap, { showApprovalBanner: false });
    }
  }

  const openChat = () => openBrainChat({ brainId: ownerMeta.ownerBrainId, projectId: appState.live.projectId, runId: activeRun.id, runTitle: activeRun.title });
  document.getElementById("btn-run-brain-chat")?.addEventListener("click", openChat);

  const moreBtn = document.getElementById("btn-run-more-menu");
  const moreMenu = document.getElementById("run-more-menu");
  if (moreBtn && moreMenu) {
    moreBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      appState.runMode.moreMenuOpen = !appState.runMode.moreMenuOpen;
      moreMenu.classList.toggle("hidden", !appState.runMode.moreMenuOpen);
      moreBtn.setAttribute("aria-expanded", appState.runMode.moreMenuOpen ? "true" : "false");
    });
    moreMenu.addEventListener("click", (e) => e.stopPropagation());
    if (!_runMoreMenuOutsideBound && typeof document !== "undefined") {
      _runMoreMenuOutsideBound = true;
      document.addEventListener("click", () => {
        if (!appState.runMode?.moreMenuOpen) return;
        appState.runMode.moreMenuOpen = false;
        document.getElementById("run-more-menu")?.classList.add("hidden");
        document.getElementById("btn-run-more-menu")?.setAttribute("aria-expanded", "false");
      });
    }
  }

  bodyEl.querySelectorAll("[data-run-menu]").forEach((item) => {
    item.addEventListener("click", () => {
      appState.runMode.moreMenuOpen = false;
      const a = item.dataset.runMenu;
      if (readOnly && a !== "brain-chat") return;
      if (a === "dispatch") openDispatchModal({ run: activeRun });
      else if (a === "handoff") openDispatchModal({ run: activeRun, mode: "handoff" });
      else if (a === "brain-chat") openChat();
      else if (a === "cancel") cancelLiveRun(activeRun.id);
      else if (a === "archive") archiveLiveRun(activeRun.id, true);
      else if (a === "unarchive") archiveLiveRun(activeRun.id, false);
    });
  });
  const autonomySelect = bodyEl.querySelector("[data-run-autonomy]");
  if (autonomySelect) {
    if (readOnly) autonomySelect.disabled = true;
    autonomySelect.addEventListener("change", (e) => {
      if (readOnly) return;
      updateLiveRunAutonomy(activeRun.id, e.target.value, e.target);
    });
  }
  bodyEl.querySelector("[data-finish-run]")?.addEventListener("click", (e) => { if (!readOnly) finishLiveRun(e.currentTarget.dataset.finishRun); });
  bodyEl.querySelectorAll("[data-approve-dag]").forEach((b) => b.addEventListener("click", () => { if (!readOnly) approveLiveRunDag(b.dataset.approveDag); }));
  bodyEl.querySelectorAll("[data-reject-dag]").forEach((b) => b.addEventListener("click", () => { if (!readOnly) rejectLiveRunDag(b.dataset.rejectDag); }));
  document.getElementById("btn-run-view-list")?.addEventListener("click", () => {
    if (typeof opts.onViewChange === "function") opts.onViewChange("list");
    else { appState.runMode.detailView = "list"; renderRunDetailPane(runs, activeRun, opts); }
  });
  document.getElementById("btn-run-view-dag")?.addEventListener("click", () => {
    if (typeof opts.onViewChange === "function") opts.onViewChange("dag");
    else { appState.runMode.detailView = "dag"; renderRunDetailPane(runs, activeRun, opts); }
  });
  bodyEl.querySelectorAll("[data-run-task-id]").forEach((row) => {
    row.addEventListener("click", () => {
      if (typeof openTaskDrawer === "function") {
        openTaskDrawer(row.dataset.runTaskRun, row.dataset.runTaskId);
      } else {
        appState.focusedRunId = row.dataset.runTaskRun;
        appState.selection = { type: "task", runId: row.dataset.runTaskRun, taskId: row.dataset.runTaskId };
        appState.lastTaskRef = { runId: row.dataset.runTaskRun, taskId: row.dataset.runTaskId };
        renderAll({ forceInspector: true });
      }
    });
  });
}

function focusRunInRunMode(runId) {
  if (!runId) return;
  appState.focusedRunId = runId;
  if (typeof focusChatConversation === "function") {
    // F54: a run is shown in the Runs tab of the conversation it belongs to (earlier runs as read-only `run:<id>` entries).
    focusChatConversation(chatConversationOfRun(runId), { tab: "runs", runId });
    return;
  }
  if (appState.runMode) appState.runMode.moreMenuOpen = false;
  if (typeof setStudioMode === "function" && appState.studioMode !== "run") {
    setStudioMode("run");
  } else if (typeof renderAll === "function") {
    renderAll({ forceInspector: true });
  }
}

function renderRunMode() {
  if (typeof renderChatCenter === "function") {
    // F54: run mode is the chat run center (chat.js); the run detail above is its expandable run overview.
    renderChatCenter();
  } else {
    const runs = getRunModeRuns();
    const activeRun = resolveActiveRunForRunMode(runs);
    renderRunListPane(runs, activeRun);
    renderRunDetailPane(runs, activeRun);
  }
  if (typeof renderInboxPane === "function") renderInboxPane();
}
