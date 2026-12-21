/* Topology Studio · Slide-out task detail drawer (§6.1). Classic script sharing the global scope; load order is set in index.html. */

const taskDrawerState = {
  open: false,
  runId: null,
  taskId: null,
  rejectOpen: false,
  rejectDraft: "",
  techOpen: false,
  reportOpen: false,
  processOpen: null, // null: open only when the task failed or waits for a decision
  retryOptionsOpen: false,
  retryFromBase: false,
  pendingOpenDiff: false,
  openLogKeys: new Set(),
  _escBound: false,
};

function isEditingTaskDrawer() {
  const active = typeof document !== "undefined" ? document.activeElement : null;
  const drawer = typeof document !== "undefined" ? document.getElementById("task-drawer") : null;
  if (!active || !drawer || !drawer.contains(active)) return false;
  const tag = (active.tagName || "").toUpperCase();
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || active.isContentEditable
    || Boolean(active.closest?.("#drawer-reject-box, #retry-verify-box"));
}

function openTaskDrawer(runId, taskId, { openDiff = false } = {}) {
  if (!runId || !taskId) return;
  if (taskDrawerState.taskId !== taskId) {
    taskDrawerState.rejectOpen = false;
    taskDrawerState.rejectDraft = "";
    taskDrawerState.techOpen = false;
    taskDrawerState.processOpen = null;
    taskDrawerState.reportOpen = false;
    taskDrawerState.retryOptionsOpen = false;
    taskDrawerState.retryFromBase = false;
    taskDrawerState.openLogKeys.clear();
    if (typeof resetTaskDiffState === "function") resetTaskDiffState();
  }
  taskDrawerState.open = true;
  taskDrawerState.runId = runId;
  taskDrawerState.taskId = taskId;
  taskDrawerState.pendingOpenDiff = Boolean(openDiff);
  appState.focusedRunId = runId;
  appState.selection = { type: "task", runId, taskId };
  appState.lastTaskRef = { runId, taskId };
  if (!taskDrawerState._escBound && typeof document !== "undefined") {
    taskDrawerState._escBound = true;
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && taskDrawerState.open && !appState.taskSessionOpen) closeTaskDrawer();
    });
    document.getElementById("task-drawer-backdrop")?.addEventListener("click", () => closeTaskDrawer());
  }
  if (typeof renderAll === "function") renderAll({ forceInspector: true });
  else renderTaskDrawer({ force: true });
  if (typeof syncPhoneHistory === "function") syncPhoneHistory();
}

function closeTaskDrawer({ render = true } = {}) {
  taskDrawerState.open = false;
  taskDrawerState.runId = null;
  taskDrawerState.taskId = null;
  taskDrawerState.rejectOpen = false;
  taskDrawerState.rejectDraft = "";
  taskDrawerState.pendingOpenDiff = false;
  if (typeof resetTaskDiffState === "function") resetTaskDiffState();
  if (appState.selection?.type === "task") appState.selection = null;
  const drawerEl = typeof document !== "undefined" ? document.getElementById("task-drawer") : null;
  const backdropEl = typeof document !== "undefined" ? document.getElementById("task-drawer-backdrop") : null;
  const contentEl = typeof document !== "undefined" ? document.getElementById("task-drawer-content") : null;
  drawerEl?.classList.add("hidden");
  backdropEl?.classList.add("hidden");
  if (contentEl) {
    contentEl.dataset.drawerRenderSig = "";
    contentEl.innerHTML = "";
  }
  if (typeof syncPhoneHistory === "function") syncPhoneHistory();
  if (render && typeof renderAll === "function") renderAll({ forceInspector: true });
}

function _drawerTechSectionHtml(task, detail, rawStatus, latestReport) {
  const rows = [];
  if (task.id) rows.push([t("drawer.tech.taskId"), `<code>${esc(task.id)}</code>`]);
  if (rawStatus) rows.push([t("drawer.tech.rawStatus"), `<code>${esc(rawStatus)}</code>`]);
  if (task.attempt_no != null) rows.push([t("drawer.tech.attempts"), `<code>${esc(task.attempt_no)}${task.max_retries != null ? ` / ${esc(task.max_retries)}` : ""}</code>`]);
  if (task.target_agent) {
    const targetIcon = typeof agentIconForAgent === "function" ? agentIconForAgent(task.target_agent) : "";
    rows.push([t("drawer.tech.targetAgent"), `${targetIcon}<code>${esc(task.target_agent)}</code>`]);
  }
  if (detail?.task?.dispatcher) rows.push([t("drawer.tech.dispatcher"), `<code>${esc(detail.task.dispatcher)}</code>`]);
  const model = String(latestReport?.model ?? "").trim();
  const effort = String(latestReport?.reasoning_effort ?? "").trim();
  if (model) rows.push([t("drawer.tech.model"), `<code>${esc(model)}</code>${effort ? ` · <code>${esc(effort)}</code>` : ""}`]);
  const choice = detail?.attempts?.[0]?.model_choice;
  const asked = choice?.requested || (detail?.attempts?.length ? "" : detail?.task?.spec?.reasoning_effort) || "";
  if (asked) {
    const note = choice?.not_applied ? t(`taskEffort.notApplied.${choice.not_applied}`) : "";
    rows.push([t("taskEffort.label"), `<code>${esc(asked)}</code>${note ? `<span class="muted text-xs"> ${esc(note)}</span>` : ""}`]);
  }
  const timeout = typeof formatTaskTimeoutLabel === "function" ? formatTaskTimeoutLabel(detail?.task?.spec?.execution_limits?.timeout_sec) : "";
  if (timeout) rows.push([t("drawer.tech.timeout"), `<code>${esc(timeout)}</code>`]);
  const usageText = typeof usageSummaryText === "function" ? usageSummaryText(task.usage) : "";
  if (usageText) rows.push([t("drawer.tech.usage"), `<code>${esc(usageText)}</code>`]);
  if (task.worktree_branch) rows.push([t("drawer.tech.branch"), `<code>${esc(task.worktree_branch)}</code>`]);
  if (task.head_commit) rows.push([t("drawer.tech.commit"), `<code>${esc(task.head_commit.slice(0, 12))}</code>`]);
  const progress = detail?.task?.progress || task.progress || null;
  const lastAction = typeof progress?.last_action === "string" ? progress.last_action.trim() : "";
  if (lastAction) rows.push([t("drawer.tech.lastAction"), `<code>${esc(lastAction)}</code>`]);
  if (Array.isArray(task.depends_on) && task.depends_on.length) rows.push([t("drawer.tech.dependsOn"), `<code>${esc(task.depends_on.join(", "))}</code>`]);

  const vResults = latestReport?.verification_results || task.verification || [];
  const verifyHtml = vResults.length
    ? `<div class="task-drawer-tech-block"><div class="task-drawer-sublabel">${esc(t("drawer.tech.verifyTitle"))}</div><div class="task-drawer-verify-list">${vResults.map((v) => {
        const mark = v.skipped ? t("drawer.tech.verifyNotRun") : v.passed === true ? t("drawer.tech.verifyPass") : v.passed === false ? t("drawer.tech.verifyFail") : t("drawer.tech.verifyRunning");
        const cls = v.skipped ? "tone-neutral" : v.passed === true ? "tone-ok" : v.passed === false ? "tone-danger" : "tone-neutral";
        const code = !v.skipped && v.exit_code !== null && v.exit_code !== undefined ? `exit=${v.exit_code}` : "";
        return `<div class="task-drawer-verify-row"><div class="task-drawer-verify-head"><span class="task-drawer-verify-badge ${cls}">${esc(mark)}</span><code>${esc(v.name || "")}</code>${code ? `<span class="muted text-xs">${esc(code)}</span>` : ""}</div>${v.output_tail ? `<pre class="live-verify-log">${esc(v.output_tail)}</pre>` : ""}</div>`;
      }).join("")}</div></div>`
    : "";

  const logs = Array.isArray(detail?.logs) ? detail.logs : [];
  const logsHtml = logs.length
    ? `<div class="task-drawer-tech-block"><div class="task-drawer-sublabel">${esc(t("drawer.tech.logsTitle"))}</div>${logs.map((lg) => {
        const lkey = `log:${lg.artifact_id || lg.filename}`;
        return `<details class="task-drawer-log" data-drawer-log-key="${esc(lkey)}"${taskDrawerState.openLogKeys.has(lkey) ? " open" : ""}><summary class="text-xs muted">${esc(lg.filename)}${lg.attempt_no ? ` · a${esc(lg.attempt_no)}` : ""}${lg.truncated ? esc(t("drawer.tech.truncated")) : ""}</summary><pre class="session-pre">${esc(lg.content || "")}</pre></details>`;
      }).join("")}</div>`
    : "";

  return `<details id="task-drawer-tech" class="task-drawer-tech"${taskDrawerState.techOpen ? " open" : ""}>
    <summary class="task-drawer-tech-summary">${esc(t("drawer.tech.summary"))}</summary>
    <div class="task-drawer-tech-body">
      <dl class="task-drawer-kv">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join("")}</dl>
      ${verifyHtml}${logsHtml}
    </div>
  </details>`;
}

function renderTaskDrawer({ force = false } = {}) {
  const drawerEl = typeof document !== "undefined" ? document.getElementById("task-drawer") : null;
  const backdropEl = typeof document !== "undefined" ? document.getElementById("task-drawer-backdrop") : null;
  const contentEl = typeof document !== "undefined" ? document.getElementById("task-drawer-content") : null;
  if (!drawerEl || !contentEl) return;

  if (!taskDrawerState.open || !taskDrawerState.runId || !taskDrawerState.taskId) {
    drawerEl.classList.add("hidden");
    backdropEl?.classList.add("hidden");
    return;
  }
  if (!force && isEditingTaskDrawer()) return;

  const found = typeof findRunAndTask === "function" ? findRunAndTask(taskDrawerState.runId, taskDrawerState.taskId) : null;
  if (!found?.run || !found?.task) {
    closeTaskDrawer({ render: false });
    return;
  }

  const { run, task } = found;
  const invMap = typeof getAllInventoryMap === "function" ? getAllInventoryMap() : new Map();
  let detail = null, detailFp = "none";
  if (task._live) {
    const cached = appState.live.selectedTaskDetail?.taskId === task.id ? appState.live.selectedTaskDetail : null;
    if (cached?.data) { detail = cached.data; detailFp = cached.fp || "loaded"; }
    else {
      detailFp = cached?.error ? "err" : "loading";
      if (appState.live.loadingTaskKey !== task.id && typeof loadLiveTaskDetail === "function") loadLiveTaskDetail(task.id, "drawer");
    }
  }

  const rawStatus = detail?.task?.status || task.raw_status || task.status || "";
  const tasksById = new Map((run.tasks || []).filter((t) => t?.id).map((t) => [t.id, t]));
  const mergeCheck = rawStatus === "MERGE_VERIFYING" && typeof projectMergeChecks === "function"
    ? projectMergeChecks(appState.live.projectId)?.active?.find((i) => i.task_id === task.id && i.run_id === run.id) || null
    : null;
  const statusInfo = typeof taskStatusLine === "function"
    ? taskStatusLine(task, { detail, tasksById, mergeCheck, invMap })
    : { phase: "—", text: statusText(rawStatus), tone: "neutral" };

  const needsOperator = Boolean(detail?.task?.needs_operator ?? task.needs_operator);
  const escalationReasons = detail?.task?.escalation_reasons ?? task.escalation_reasons ?? [];
  const diffAttempt = task._live ? (detail?.attempts || []).find((a) => a && a.report) || null : null;
  const diffProjectId = detail?.task?.project_id || appState.live.projectId || "";
  const diffAttemptNo = diffAttempt?.attempt_no ?? null;
  const diffKey = diffAttempt && diffProjectId && typeof taskDiffKey === "function" ? taskDiffKey(diffProjectId, task.id, diffAttemptNo) : null;
  if (typeof taskDiffState !== "undefined" && taskDiffState.key && taskDiffState.key !== diffKey && typeof resetTaskDiffState === "function") resetTaskDiffState();
  const isDiffOpen = Boolean(diffKey && typeof taskDiffState !== "undefined" && taskDiffState.open && taskDiffState.key === diffKey);

  const progress = detail?.task?.progress || task.progress || null;
  const workersSig = (appState.live.workers || []).map((w) => `${w.agent_id}:${w.health}`).join(",");
  const phone = typeof isPhoneLayout === "function" && isPhoneLayout();
  const langSig = typeof getLang === "function" ? getLang() : "zh";
  const stage = task.stage || detail?.task?.stage;
  const verification = rawStatus === "RUNNING" && stage === "VERIFYING"
    ? (task.progress === undefined ? progress : task.progress)?.verification
    : null;
  const verificationStart = Date.parse(verification?.started_at);
  const elapsed = Math.max(0, Math.floor((Date.now() - verificationStart) / 1000));
  const verificationLabel = verification && Number.isFinite(elapsed)
    ? t("drawer.verificationProgress", {
        name: verification.name, index: verification.index, total: verification.total,
        minutes: Math.floor(elapsed / 60), seconds: elapsed % 60,
      })
    : "";
  const renderSig = [langSig, phone ? 1 : 0, run.id, task.id, rawStatus, task.attempt_no || 0, statusInfo.phase, statusInfo.text, statusInfo.tone, needsOperator ? 1 : 0, escalationReasons.join(";"), task.branch_deleted ? 1 : 0, detailFp, isDiffOpen ? 1 : 0, taskDrawerState.rejectOpen ? 1 : 0, taskDrawerState.pendingOpenDiff ? 1 : 0, progress?.last_action || "", progress?.files_changed ?? "", progress?.idle_sec ?? "", progress?.stalled ? 1 : 0, verificationLabel, verification?.tail || "", workersSig].join("|");

  drawerEl.classList.remove("hidden");
  backdropEl?.classList.remove("hidden");
  if (!force && contentEl.dataset.drawerRenderSig === renderSig) return;

  const prevReject = contentEl.querySelector("#drawer-reject-input");
  if (prevReject) taskDrawerState.rejectDraft = prevReject.value;
  const prevVerifyBox = contentEl.querySelector("#retry-verify-box");
  contentEl.dataset.drawerRenderSig = renderSig;

  const latestReport = diffAttempt?.report || null;
  const executorAgent = invMap.get(task.assignee_agent_id) || invMap.get(task.target_agent) || null;
  const executorId = task.target_agent || task.assignee_agent_id || "";
  const executorLabel = executorAgent?.name || executorId;
  const executorIcon = executorId && typeof agentIconForAgent === "function" ? agentIconForAgent(executorAgent || executorId) : "";

  const showEscList = needsOperator && Array.isArray(escalationReasons) && escalationReasons.filter(Boolean).length > 0 && rawStatus !== "NEEDS_DECISION";
  const reportSummary = String(latestReport?.summary || "").trim();
  const blockers = Array.isArray(latestReport?.blockers) ? latestReport.blockers.filter(Boolean) : [];
  // B87 ⑥: advisory, from the Broker: far more tests skipped than in the last accepted task.
  const verifyWarnings = Array.isArray(diffAttempt?.verification_warnings) ? diffAttempt.verification_warnings.filter(Boolean) : [];
  // B162: files outside the task's scope, from the Broker by the accept gate's own rule.
  const scopeOutside = Array.isArray(diffAttempt?.scope_outside) ? diffAttempt.scope_outside.filter(Boolean) : [];
  const timeline = detail && typeof translateTaskEventsToTimeline === "function" ? translateTaskEventsToTimeline(detail.events || []) : [];

  const canApprove = task._live && rawStatus === "AWAITING_APPROVAL";
  const canReview = task._live && LIVE_REVIEW_STATUSES.includes(rawStatus);
  const canReject = task._live && rawStatus === "IN_REVIEW";
  const canRetry = task._live && LIVE_RETRY_STATUSES.includes(rawStatus);
  const canDrop = task._live && !["ACCEPTED", "DROPPED", "CANCELLED"].includes(rawStatus);
  const canArchive = task._live && (Boolean(task.archived_at) || LIVE_ARCHIVABLE_TASK_STATUSES.includes(rawStatus));

  const isExplore = Boolean(task.explore);
  const exploreKept = isExplore && task._live && !task.branch_deleted && Boolean(task.worktree_branch)
    && LIVE_TERMINAL_TASK_STATUSES.includes(rawStatus);
  const exploreHtml = isExplore || task.base_from_task
    ? `<section class="task-drawer-section" data-explore-section>
        ${task.base_from_task ? `<div class="text-xs">${esc(t("explore.continues", { id: task.base_from_task }))}</div>` : ""}
        ${isExplore ? `<div class="text-xs">${esc(t("explore.drawerNote"))}</div>` : ""}
        ${isExplore && task.worktree_branch ? `<div class="task-drawer-explore-branch">${esc(t("drawer.tech.branch"))}: <code>${esc(task.worktree_branch)}</code>${task.branch_deleted ? ` · ${esc(t("explore.branchGone"))}` : ""}</div>` : ""}
        ${exploreKept ? `<div class="task-drawer-actions">
          ${rawStatus === "ACCEPTED" ? `<button id="btn-drawer-explore-continue" type="button" class="btn btn-primary btn-sm">${esc(t("explore.btnContinue"))}</button>` : ""}
          <button id="btn-drawer-explore-delete" type="button" class="btn btn-danger btn-sm">${esc(t("explore.btnDelete"))}</button>
        </div>` : ""}
      </section>`
    : "";

  const btns = [];
  if (canApprove) {
    btns.push(`<button id="btn-drawer-approve-task" type="button" class="btn btn-success btn-sm">${esc(t("drawer.btnApproveTask"))}</button>`);
    btns.push(`<button id="btn-drawer-approve-dag" type="button" class="btn btn-secondary btn-sm">${esc(t("drawer.btnApproveDag"))}</button>`);
    btns.push(`<button id="btn-drawer-reject-dag" type="button" class="btn btn-secondary btn-sm">${esc(t("drawer.btnRejectDag"))}</button>`);
  }
  if (canReview) btns.push(`<button id="btn-drawer-accept" type="button" class="btn btn-success btn-sm">${esc(t(isExplore ? "explore.btnAccept" : "drawer.btnAccept"))}</button>`);
  if (canReject) btns.push(`<button id="btn-drawer-reject-toggle" type="button" class="btn btn-secondary btn-sm" aria-expanded="${taskDrawerState.rejectOpen ? "true" : "false"}">${esc(t("drawer.btnReject"))}</button>`);
  if (canRetry) btns.push(`<button id="btn-drawer-retry" type="button" class="btn btn-primary btn-sm">${uiIcon("retry", 16)}${esc(t("drawer.btnRetry"))}</button>`);
  // The rarer actions: in the row on a wide screen, behind "more" on a phone.
  const more = [];
  if (task._live) more.push(`<button id="btn-drawer-continue" type="button" class="btn btn-secondary btn-sm">${esc(t("drawer.btnContinue"))}</button>`);
  if (canArchive) {
    const label = esc(t(task.archived_at ? "drawer.btnUnarchive" : "drawer.btnArchive"));
    const archived = task.archived_at ? "false" : "true";
    more.push(phone
      ? `<button id="btn-drawer-archive" type="button" class="btn btn-ghost btn-sm" data-archived="${archived}">${label}</button>`
      : `<button id="btn-drawer-archive" type="button" class="btn btn-ghost btn-sm btn-square" data-archived="${archived}" title="${label}" aria-label="${label}">${uiIcon(task.archived_at ? "unarchive" : "archive")}</button>`);
  }
  if (canDrop) more.push(`<button id="btn-drawer-drop" type="button" class="btn btn-danger btn-sm">${esc(t("drawer.btnDrop"))}</button>`);
  const actionsHtml = btns.join("") + (phone ? moreMenuHtml(more) : more.join(""));
  const processOpen = taskDrawerState.processOpen ?? (rawStatus.startsWith("FAILED") || rawStatus === "NEEDS_DECISION");
  const times = timeline.map((it) => it.time).filter(Boolean);
  const [from = "", to = ""] = [times[0], times[times.length - 1]];
  // "12-19 22:44 – 22:46": the end repeats the day only when it is another one.
  const until = to.split(" ")[0] === from.split(" ")[0] ? to.split(" ").pop() : to;
  const span = from === to ? from : `${from} – ${until}`;
  const processMeta = timeline.length ? [t("drawer.processMeta", { count: timeline.length }), span].filter(Boolean).join(" · ") : "";

  const baseVer = detail?.task?.spec?.verification || { commands: [], require_clean_git_diff: false };
  const specCmds = Array.isArray(baseVer.commands) ? baseVer.commands : [];
  const retryOptionsHtml = canRetry
    ? `<details id="drawer-retry-options" class="task-drawer-retry-options"${taskDrawerState.retryOptionsOpen ? " open" : ""}>
        <summary class="text-xs muted">${esc(t("drawer.retryOptionsTitle"))}</summary>
        <div class="task-drawer-retry-options-body">
          <div class="form-group" style="margin-bottom:8px">
            <label class="form-label" for="sel-live-retry-agent">${esc(t("drawer.retryAgentLabel"))}</label>
            <select id="sel-live-retry-agent" class="select">${(appState.live.workers || []).map((w) => `<option value="${esc(w.agent_id)}" ${w.agent_id === task.target_agent ? "selected" : ""}>${esc(w.agent_id)} (${esc(w.executor_type)} · ${esc(healthText(w.health))})</option>`).join("") || `<option value="${esc(task.target_agent || "")}">${esc(task.target_agent || "")}</option>`}</select>
          </div>
          <label class="form-check" style="display:flex;gap:6px;align-items:flex-start;margin-bottom:8px">
            <input id="chk-live-retry-from-base" type="checkbox"${taskDrawerState.retryFromBase ? " checked" : ""} />
            <span class="text-xs">${esc(t("drawer.retryFromBase"))}</span>
          </label>
          <div id="retry-verify-slot"><details id="retry-verify-box" class="verify-patch-details" data-task-id="${esc(task.id)}">
            <summary class="text-xs muted" style="cursor:pointer">${esc(t("drawer.retryVerifySummary", { count: specCmds.length }))}</summary>
            <div class="verify-patch-body">
              <div class="post-merge-command-list" data-verify-cmd-list>${specCmds.map((c, i) => verificationCommandRowHtml(c, i)).join("")}</div>
              <button type="button" class="btn btn-secondary btn-xs" data-add-command style="margin-top:6px">${esc(t("drawer.addVerifyBtn"))}</button>
              <div class="text-xs post-merge-error verify-patch-error" role="alert"></div>
            </div>
          </details></div>
        </div>
      </details>`
    : "";

  contentEl.innerHTML = `
    <div class="task-drawer-header">
      <div class="task-drawer-header-meta">
        ${executorLabel ? `<span class="task-drawer-executor">${executorIcon}${esc(executorLabel)}</span>` : ""}
        <button id="btn-close-task-drawer" type="button" class="btn-icon" aria-label="${esc(t("drawer.closeAria"))}">${uiIcon("close")}</button>
      </div>
      <h2 id="task-drawer-title" class="task-drawer-title">${esc(task.title)}${explorePillHtml(task)}${taskEffortPillHtml(task)}</h2>
    </div>
    <div class="task-drawer-scroll">
      <div class="task-drawer-banner tone-${esc(statusInfo.tone)}" role="status">
        <div class="task-drawer-banner-main">
          ${statusInfo.phase && statusInfo.phase !== "—" ? `<span class="task-drawer-phase-tag">${esc(statusInfo.phase)}</span>` : ""}
          <span class="task-drawer-banner-text">${esc(statusInfo.text)}</span>
        </div>
        ${verificationLabel ? `<div class="text-xs" data-verification-progress>${esc(verificationLabel)}${verification.tail ? `<pre class="live-verify-log">${esc(verification.tail)}</pre>` : ""}</div>` : ""}
        ${showEscList ? `<ul class="task-drawer-escalation-list">${escalationReasons.filter(Boolean).map((r) => `<li>${esc(r)}</li>`).join("")}</ul>` : ""}
      </div>
      ${exploreHtml}
      <section class="task-drawer-section">
        <h3 class="task-drawer-section-title">${esc(t("drawer.whatItDidTitle"))}</h3>
        ${reportSummary ? `<div class="task-drawer-summary-text md-body">${typeof renderMarkdown === "function" ? renderMarkdown(reportSummary) : esc(reportSummary)}</div>` : `<div class="muted text-xs">${esc(rawStatus === "CANCELLED" || rawStatus === "DROPPED" ? t("drawer.noSummaryClosed") : t("drawer.noSummaryOpen"))}</div>`}
        ${latestReport?.details ? `<details class="task-drawer-fold" id="drawer-report-details"${taskDrawerState.reportOpen ? " open" : ""}><summary class="task-drawer-fold-summary">${esc(t("drawer.fullReport"))}</summary><div class="task-drawer-summary-text md-body">${renderMarkdown(String(latestReport.details))}</div></details>` : ""}
        ${blockers.length ? `<div class="task-drawer-blockers"><div class="task-drawer-sublabel">${esc(t("drawer.blockersTitle"))}</div><ul>${blockers.map((b) => `<li>${esc(b)}</li>`).join("")}</ul></div>` : ""}
        ${scopeOutside.length ? `<div class="task-drawer-verify-warnings" data-scope-outside><div class="task-drawer-sublabel">${esc(t("drawer.scopeOutsideTitle", { count: scopeOutside.length }))}</div><div class="text-xs">${esc(t("drawer.scopeOutsideHint"))}</div><ul>${scopeOutside.map((f) => `<li><code>${esc(f)}</code></li>`).join("")}</ul></div>` : ""}
        ${verifyWarnings.length ? `<div class="task-drawer-verify-warnings" data-verify-warnings><div class="task-drawer-sublabel">${esc(t("drawer.verifyWarningsTitle"))}</div><div class="text-xs">${esc(t("drawer.verifyWarningsHint"))}</div><ul>${verifyWarnings.map((w) => `<li><code>${esc(w)}</code></li>`).join("")}</ul></div>` : ""}
      </section>
      ${diffAttempt && typeof renderTaskDiffCardHtml === "function" ? `<section class="task-drawer-section">${renderTaskDiffCardHtml(diffProjectId, task.id, diffAttemptNo)}</section>` : ""}
      <details id="drawer-process" class="task-drawer-section task-drawer-fold"${processOpen ? " open" : ""}>
        <summary class="task-drawer-fold-summary">${esc(t("drawer.processTitle"))}<span class="task-drawer-fold-meta">${esc(processMeta)}</span></summary>
        ${!detail && detailFp === "loading" ? `<div class="muted text-xs">${esc(t("drawer.processLoading"))}</div>` : timeline.length === 0 ? `<div class="muted text-xs">${esc(t("drawer.processEmpty"))}</div>` : `<ol class="task-drawer-timeline">${timeline.map((it) => `<li class="task-drawer-timeline-item tone-${esc(it.tone)}"><span class="task-drawer-timeline-dot" aria-hidden="true"></span><span class="task-drawer-timeline-text">${esc(it.text)}</span>${it.time ? `<span class="task-drawer-timeline-time">${esc(it.time)}</span>` : ""}</li>`).join("")}</ol>`}
      </details>
      ${_drawerTechSectionHtml(task, detail, rawStatus, latestReport)}
    </div>
    ${actionsHtml ? `<div class="task-drawer-foot">
        ${canReject ? `<div id="drawer-reject-box" class="task-drawer-reject-box${taskDrawerState.rejectOpen ? "" : " hidden"}"><label class="form-label" for="drawer-reject-input">${esc(t("drawer.rejectReasonLabel"))}</label><textarea id="drawer-reject-input" class="textarea" rows="3" placeholder="${esc(t("drawer.rejectReasonPlaceholder"))}">${esc(taskDrawerState.rejectDraft)}</textarea><div class="task-drawer-reject-actions"><button id="btn-drawer-reject-cancel" type="button" class="btn btn-ghost btn-xs">${esc(t("modal.cancel"))}</button><button id="btn-drawer-reject-submit" type="button" class="btn btn-primary btn-xs">${esc(t("drawer.rejectConfirmBtn"))}</button></div></div>` : ""}
        ${retryOptionsHtml}
        <div class="task-drawer-actions">${actionsHtml}</div>
      </div>` : ""}`;

  if (diffAttempt && typeof bindTaskDiffCard === "function") bindTaskDiffCard(diffProjectId, task.id, diffAttemptNo);
  if (taskDrawerState.pendingOpenDiff && diffAttempt && diffProjectId && typeof loadAndShowTaskDiff === "function") {
    taskDrawerState.pendingOpenDiff = false;
    loadAndShowTaskDiff(diffProjectId, task.id, diffAttemptNo);
  }
  const verifySlot = contentEl.querySelector("#retry-verify-slot");
  if (verifySlot) {
    if (prevVerifyBox?.dataset.taskId === task.id && prevVerifyBox.dataset.dirty === "true") {
      verifySlot.innerHTML = "";
      verifySlot.append(prevVerifyBox);
    } else {
      const box = contentEl.querySelector("#retry-verify-box");
      if (box && typeof bindVerificationCommandList === "function") {
        bindVerificationCommandList(box, {
          onDirty: () => {
            const e = box.querySelector(".verify-patch-error");
            if (!e) return;
            const res = collectVerificationCommands(box.querySelector("[data-verify-cmd-list]"), specCmds);
            e.textContent = res.error === t("liveTask.cmdMultilineErr") ? res.error : "";
          },
        });
      }
    }
  }

  contentEl.querySelector("#btn-close-task-drawer")?.addEventListener("click", () => closeTaskDrawer());
  contentEl.querySelector("#btn-drawer-approve-task")?.addEventListener("click", () => approveLiveRunDag(run.id, [task.id]));
  contentEl.querySelector("#btn-drawer-approve-dag")?.addEventListener("click", () => approveLiveRunDag(run.id));
  contentEl.querySelector("#btn-drawer-reject-dag")?.addEventListener("click", () => rejectLiveRunDag(run.id));
  contentEl.querySelector("#btn-drawer-accept")?.addEventListener("click", () => runLiveTaskAction(task.id, "accept"));
  contentEl.querySelector("#btn-drawer-explore-delete")?.addEventListener("click", () => deleteExplorationBranch(task.id));
  contentEl.querySelector("#btn-drawer-explore-continue")?.addEventListener("click", () => openDispatchModal({
    // A stopped or archived run takes no more work: the follow-up then starts a run of its own.
    run: run.archived_at || run.status === "ABORTED" ? null : run,
    preselectedAgentId: task.target_agent,
    baseFromTask: { id: task.id, title: task.title, scopePaths: detail?.task?.spec?.scope?.paths || [] },
  }));
  contentEl.querySelector("#btn-drawer-reject-toggle")?.addEventListener("click", () => {
    taskDrawerState.rejectOpen = !taskDrawerState.rejectOpen;
    contentEl.querySelector("#drawer-reject-box")?.classList.toggle("hidden", !taskDrawerState.rejectOpen);
    contentEl.querySelector("#btn-drawer-reject-toggle")?.setAttribute("aria-expanded", taskDrawerState.rejectOpen ? "true" : "false");
    if (taskDrawerState.rejectOpen) contentEl.querySelector("#drawer-reject-input")?.focus();
  });
  contentEl.querySelector("#btn-drawer-reject-cancel")?.addEventListener("click", () => {
    taskDrawerState.rejectOpen = false;
    contentEl.querySelector("#drawer-reject-box")?.classList.add("hidden");
    contentEl.querySelector("#btn-drawer-reject-toggle")?.setAttribute("aria-expanded", "false");
  });
  contentEl.querySelector("#btn-drawer-reject-submit")?.addEventListener("click", async () => {
    const input = contentEl.querySelector("#drawer-reject-input");
    const feedback = String(input?.value || "").trim();
    if (!feedback) { if (typeof showToast === "function") showToast(t("drawer.rejectReasonRequired"), "warn"); input?.focus(); return; }
    taskDrawerState.rejectOpen = false;
    taskDrawerState.rejectDraft = "";
    await runLiveTaskAction(task.id, "reject", { review_feedback: feedback, skipPrompt: true });
  });
  contentEl.querySelector("#chk-live-retry-from-base")?.addEventListener("change", (ev) => {
    taskDrawerState.retryFromBase = Boolean(ev.target.checked);
  });
  contentEl.querySelector("#btn-drawer-retry")?.addEventListener("click", async () => {
    const selAgent = contentEl.querySelector("#sel-live-retry-agent")?.value;
    const verifyBox = contentEl.querySelector("#retry-verify-box");
    const extra = {};
    if (selAgent) extra.next_target_agent = selAgent;
    if (contentEl.querySelector("#chk-live-retry-from-base")?.checked) extra.from_base = true;
    if (verifyBox && verifyBox.dataset.dirty === "true") {
      const res = buildVerificationSpecPatch(verifyBox.querySelector("[data-verify-cmd-list]"), baseVer);
      const errEl = verifyBox.querySelector(".verify-patch-error");
      if (errEl) errEl.textContent = res.error || "";
      if (res.error) {
        const retryOpts = contentEl.querySelector("#drawer-retry-options");
        if (retryOpts) {
          retryOpts.open = true;
          taskDrawerState.retryOptionsOpen = true;
        }
        verifyBox.open = true;
        if (typeof showToast === "function") showToast(res.error, "warn");
        return;
      }
      if (res.specPatch) extra.spec_patch = res.specPatch;
    } else {
      const inheritedError = validateVerificationCommandsList(baseVer.commands);
      if (inheritedError) {
        const retryOpts = contentEl.querySelector("#drawer-retry-options");
        if (retryOpts) {
          retryOpts.open = true;
          taskDrawerState.retryOptionsOpen = true;
        }
        if (verifyBox) {
          const errEl = verifyBox.querySelector(".verify-patch-error");
          if (errEl) errEl.textContent = inheritedError;
          verifyBox.open = true;
        }
        if (typeof showToast === "function") showToast(inheritedError, "warn");
        return;
      }
    }
    await runLiveTaskAction(task.id, "retry", extra);
  });
  contentEl.querySelector("#btn-drawer-continue")?.addEventListener("click", () => { if (typeof openTaskSessionModal === "function") openTaskSessionModal(run.id, task.id); });
  contentEl.querySelector("#btn-drawer-drop")?.addEventListener("click", () => runLiveTaskAction(task.id, "drop"));
  contentEl.querySelector("#btn-drawer-archive")?.addEventListener("click", (e) => archiveLiveTask(task.id, e.currentTarget.dataset.archived === "true"));
  // On the click, not on "toggle": that one also fires for the fold's own first rendering.
  contentEl.querySelector("#drawer-report-details > summary")?.addEventListener("click", (e) => { taskDrawerState.reportOpen = !e.currentTarget.parentElement.open; });
  contentEl.querySelector("#drawer-process > summary")?.addEventListener("click", (e) => { taskDrawerState.processOpen = !e.currentTarget.parentElement.open; });
  contentEl.querySelector("#task-drawer-tech")?.addEventListener("toggle", (e) => { taskDrawerState.techOpen = Boolean(e.currentTarget.open); });
  contentEl.querySelector("#drawer-retry-options")?.addEventListener("toggle", (e) => { taskDrawerState.retryOptionsOpen = Boolean(e.currentTarget.open); });
  contentEl.querySelectorAll("details[data-drawer-log-key]").forEach((d) => {
    d.addEventListener("toggle", () => {
      const k = d.dataset.drawerLogKey;
      if (k) d.open ? taskDrawerState.openLogKeys.add(k) : taskDrawerState.openLogKeys.delete(k);
    });
  });
}
