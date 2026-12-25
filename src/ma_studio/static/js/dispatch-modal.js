/* Topology Studio · One-step dispatch modal (F37 Step 4 · §6.2). Classic script sharing the global scope; load order is set in index.html. */

const _dispatchState = {
  open: false, mode: "dispatch", projectId: null, targetRun: null,
  assigneeType: "brain", selectedBrainAgentId: "", selectedAgentId: "",
  defaultCmds: [], verifyModified: false, verifyEditorOpen: false,
  verifyBannerError: "", verifyBound: false, eventsBound: false, submitting: false,
  baseFromTask: null,
};

// F69: the Broker takes explorations only for tasks that change code.
const DISPATCH_EXPLORE_TYPES = ["IMPLEMENT", "REFACTOR", "BUGFIX", "TEST"];

function _dmEl(id) { return document.getElementById(id); }

function parseDispatchPrompt(rawText) {
  const full = String(rawText ?? "").trim();
  if (!full) return { title: "", goal: "" };
  const title = full.split(/\r?\n/).map((l) => l.trim()).find(Boolean) || "";
  return { title, goal: full };
}

function parseDispatchScopePaths(rawText) {
  return String(rawText ?? "").split(/[\r\n,]+/).map((s) => s.trim()).filter(Boolean);
}

function resolveDispatchProjectId(explicitProjectId = null) {
  if (explicitProjectId) return explicitProjectId;
  if (typeof getRunModeProjectId === "function") { const p = getRunModeProjectId(); if (p) return p; }
  if (appState?.live?.projectId) return appState.live.projectId;
  return (typeof getActiveCanvas === "function" && typeof getCanvasLiveProjectId === "function")
    ? (getCanvasLiveProjectId(getActiveCanvas()) || null) : null;
}

function getDispatchBrainCandidates(projectId) {
  const canvas = typeof getActiveCanvas === "function" ? getActiveCanvas() : null;
  const invMap = typeof getAllInventoryMap === "function" ? getAllInventoryMap() : new Map();
  const canvasAgents = typeof getCanvasAgentsOnActive === "function" ? getCanvasAgentsOnActive() : [];
  const projectCardIds = new Set(
    (canvas?.cards || []).filter((c) => c.kind === "project").map((c) => invMap.get(c.entity_id))
      .filter((p) => p && (!projectId || p.project_id === projectId)).map((p) => p.id)
  );
  const edges = canvas?.edges || [];
  const out = [];
  for (const agent of canvasAgents) {
    const roleInfo = typeof getCanvasAgentRoleInfo === "function"
      ? getCanvasAgentRoleInfo(agent)
      : { isBrain: agent.role === "brain", brainReady: Boolean(agent.brain_ready), downstreamIds: [] };
    if (!roleInfo.isBrain && agent.role !== "brain") continue;
    const liveBrain = typeof liveBrainForAgent === "function" ? liveBrainForAgent(agent) : null;
    const activated = Boolean(roleInfo.brainReady || (liveBrain && !liveBrain.revoked_at));
    const connectedToProject = projectCardIds.size > 0 && edges.some(
      (e) => (e.source === agent.id && projectCardIds.has(e.target)) || (e.target === agent.id && projectCardIds.has(e.source))
    );
    out.push({
      agent, agentId: agent.id, brainId: liveBrain?.brain_id || agent.brain_id || agent.id,
      name: agent.name || agent.id, activated, connectedToProject,
      readyForProject: activated && connectedToProject, downstreamIds: roleInfo.downstreamIds || [],
    });
  }
  return out;
}

function isWorkerQuotaExhausted(worker, nowMs = Date.now()) {
  if (!worker) return false;
  if (worker.quota_exhausted === true || worker.health === "QUOTA_EXHAUSTED") return true;
  if (!worker.account || typeof worker.account !== "object") return false;
  const account = typeof accountForExecutor === "function" ? accountForExecutor(worker) : worker.account;
  for (const w of Array.isArray(account?.windows) ? account.windows : []) {
    if (!w || w.remaining_percent === null || w.remaining_percent === undefined) continue;
    let eff = typeof getEffectiveWindowPercent === "function" ? getEffectiveWindowPercent(w, nowMs) : null;
    if (eff === null) {
      const n = Number(w.remaining_percent);
      if (!Number.isFinite(n)) continue;
      const rMs = w.resets_at ? Date.parse(w.resets_at) : NaN;
      eff = Number.isFinite(rMs) && rMs <= nowMs ? 100 : Math.max(0, Math.min(100, n));
    }
    if (eff <= 0) return true;
  }
  return false;
}

function resolveDispatchAgentStatus(worker, runningAgentIds = new Set(), nowMs = Date.now()) {
  if (!worker || worker.node_status === "OFFLINE" || worker.health === "OFFLINE") {
    return { code: "offline", label: t("dm.agentStatus.offline"), willQueue: true, queueNote: t("dm.agentStatus.offlineQueue") };
  }
  if (isWorkerQuotaExhausted(worker, nowMs)) {
    return { code: "quota", label: t("dm.agentStatus.quota"), willQueue: true, queueNote: t("dm.agentStatus.quotaQueue") };
  }
  if (worker.health === "BUSY" || worker.health === "RUNNING" || runningAgentIds.has(worker.agent_id)) {
    return { code: "busy", label: t("dm.agentStatus.busy"), willQueue: false, queueNote: "" };
  }
  if (worker.health === "READY" || worker.health === "IDLE" || worker.health === "ONLINE") {
    return { code: "idle", label: t("dm.agentStatus.idle"), willQueue: false, queueNote: "" };
  }
  const fallback = typeof healthText === "function" ? healthText(worker.health) : String(worker.health || t("common.unknown"));
  return { code: "other", label: fallback, willQueue: false, queueNote: "" };
}

function getDispatchAgentEntries(nowMs = Date.now()) {
  const workers = Array.isArray(appState?.live?.workers) ? appState.live.workers : [];
  const invMap = typeof getAllInventoryMap === "function" ? getAllInventoryMap() : new Map();
  const runningIds = new Set();
  for (const run of appState?.live?.mappedRuns || []) {
    for (const t of run.tasks || []) if (t.status === "RUNNING" && t.target_agent) runningIds.add(t.target_agent);
  }
  return workers.map((w) => ({
    agentId: w.agent_id,
    agent: invMap.get(w.agent_id) || null,
    worker: w,
    name: invMap.get(w.agent_id)?.name || w.agent_id,
    executorType: w.executor_type || "",
    nodeId: w.node_id || "",
    status: resolveDispatchAgentStatus(w, runningIds, nowMs),
  }));
}

function setDispatchModalError(message) {
  const errEl = _dmEl("dm-error");
  if (!errEl) return;
  const text = String(message ?? "").trim();
  errEl.textContent = text;
  errEl.classList.toggle("hidden", !text);
}

function dispatchReviewOf(taskType) {
  const taskId = document.getElementById("dm-review-task")?.value.trim() || "";
  const head = (document.getElementById("dm-review-head")?.value.trim() || "").toLowerCase();
  if (taskType !== "REVIEW" || (!taskId && !head)) return null;
  if (!taskId || !/^[0-9a-f]{7,64}$/.test(head)) {
    if (typeof showToast === "function") showToast(t("dm.reviewInvalidToast"), "warn");
    return false;
  }
  return { task_id: taskId, head_commit: head };
}

function syncDispatchReviewFields() {
  const isReview = _dmEl("dm-task-type")?.value === "REVIEW";
  _dmEl("dm-review-wrap")?.classList.toggle("hidden", !isReview);
  if (isReview && _dmEl("dm-sandbox")) _dmEl("dm-sandbox").value = "read-only";
  syncDispatchExploreField();
}

/** F69: the exploration checkbox shows only where it applies; hidden means off. */
function syncDispatchExploreField() {
  const applies = DISPATCH_EXPLORE_TYPES.includes(_dmEl("dm-task-type")?.value) && _dmEl("dm-sandbox")?.value !== "read-only";
  _dmEl("dm-explore-wrap")?.classList.toggle("hidden", !applies);
  if (!applies && _dmEl("dm-explore")) _dmEl("dm-explore").checked = false;
}

/** F72: less effort for this task alone; only the levels below the chosen Agent's own, so none without one. */
function syncDispatchEffortField() {
  const worker = getDispatchAgentEntries().find((e) => e.agentId === _dispatchState.selectedAgentId)?.worker;
  const own = worker?.reasoning_effort || "";
  const lower = own ? EFFORT_OPTIONS.slice(1, Math.max(1, EFFORT_OPTIONS.findIndex((o) => o.value === own)))
    .filter((o) => !Array.isArray(worker.effort_levels) || worker.effort_levels.includes(o.value)) : [];
  const sel = _dmEl("dm-effort");
  _dmEl("dm-effort-wrap")?.classList.toggle("hidden", !lower.length);
  if (!sel) return;
  const current = lower.some((o) => o.value === sel.value) ? sel.value : "";
  sel.innerHTML = `<option value="">${esc(t("taskEffort.asCard", { effort: own }))}</option>` +
    lower.map((o) => `<option value="${o.value}">${esc(o.label)}</option>`).join("");
  sel.value = current;
}

function renderDispatchBaseFromTask() {
  const base = _dispatchState.baseFromTask;
  const el = _dmEl("dm-base-from");
  if (el) { el.textContent = base ? t("explore.dispatchBase", { title: base.title || base.id, id: base.id }) : ""; el.classList.toggle("hidden", !base); }
  _dmEl("dm-choice-brain")?.classList.toggle("hidden", Boolean(base));  // a Brain plans its own tasks
}

function renderDispatchBrainSection() {
  const brainPanel = _dmEl("dm-brain-panel");
  const brainSel = _dmEl("dm-brain-select");
  const brainHint = _dmEl("dm-brain-hint");
  const candidates = getDispatchBrainCandidates(_dispatchState.projectId);
  if (brainSel) {
    if (candidates.length === 0) {
      brainSel.innerHTML = `<option value="">${esc(t("dm.noBrainOption"))}</option>`;
      _dispatchState.selectedBrainAgentId = "";
    } else {
      if (!candidates.some((c) => c.agentId === _dispatchState.selectedBrainAgentId)) {
        _dispatchState.selectedBrainAgentId = (candidates.find((c) => c.readyForProject) || candidates.find((c) => c.activated) || candidates[0]).agentId;
      }
      brainSel.innerHTML = candidates.map((c) => {
        const tag = c.readyForProject
          ? t("dm.brainTagReady")
          : c.activated
          ? t("dm.brainTagActivated")
          : t("dm.brainTagInactive");
        return `<option value="${esc(c.agentId)}" ${c.agentId === _dispatchState.selectedBrainAgentId ? "selected" : ""}>${esc(t("dm.brainOptionFmt", { name: c.name, tag }))}</option>`;
      }).join("");
      brainSel.value = _dispatchState.selectedBrainAgentId;
    }
  }
  if (brainHint) {
    const chosen = candidates.find((c) => c.agentId === _dispatchState.selectedBrainAgentId) || null;
    if (!chosen) brainHint.textContent = t("dm.brainHintEmpty");
    else if (!chosen.activated && _dispatchState.mode !== "handoff") brainHint.textContent = t("dm.brainHintInactive", { name: chosen.name });
    else if (!chosen.connectedToProject && _dispatchState.mode !== "handoff") brainHint.textContent = t("dm.brainHintUnconnected", { name: chosen.name });
    else {
      const teammates = chosen.downstreamIds.length
        ? t("dm.brainHintTeammates", { list: chosen.downstreamIds.join(t("common.listSep")) })
        : t("dm.brainHintNoTeammates");
      brainHint.textContent = t("dm.brainHintReady", { name: chosen.name, brainId: chosen.brainId, teammates });
    }
  }
  brainPanel?.classList.toggle("hidden", _dispatchState.assigneeType !== "brain");
}

function renderDispatchAgentList() {
  const agentPanel = _dmEl("dm-agent-panel");
  const listEl = _dmEl("dm-agent-list");
  const entries = getDispatchAgentEntries();
  if (listEl) {
    if (entries.length === 0) {
      listEl.innerHTML = `<div class="muted text-xs dm-agent-empty">${esc(t("dm.noAgentEmpty"))}</div>`;
      _dispatchState.selectedAgentId = "";
    } else {
      if (!entries.some((e) => e.agentId === _dispatchState.selectedAgentId)) {
        _dispatchState.selectedAgentId = (entries.find((e) => e.status.code === "idle") || entries[0]).agentId;
      }
      listEl.innerHTML = entries.map((e) => {
        const checked = e.agentId === _dispatchState.selectedAgentId;
        const queueTag = e.status.willQueue ? `<span class="dm-agent-queue-note">${esc(e.status.queueNote || t("dm.agentStatus.willQueue"))}</span>` : "";
        const meta = [e.executorType, e.nodeId ? `@${e.nodeId}` : ""].filter(Boolean).join(" ");
        const iconHtml = typeof agentIconForAgent === "function" ? agentIconForAgent(e.agent || e.agentId, e.worker || null) : "";
        return `<label class="dm-agent-item ${checked ? "is-selected" : ""} is-${esc(e.status.code)}" data-agent-option="${esc(e.agentId)}">
          <input type="radio" name="dm-agent" value="${esc(e.agentId)}" ${checked ? "checked" : ""} />
          <div class="dm-agent-item-main">
            <div class="dm-agent-item-top"><span class="dm-agent-name">${iconHtml}${esc(e.name)}</span><span class="dm-agent-sep" aria-hidden="true">·</span><span class="dm-agent-status status-badge-${esc(e.status.code)}">${esc(e.status.label)}</span>${queueTag}</div>
            ${meta ? `<div class="dm-agent-meta muted text-xs">${esc(meta)}</div>` : ""}
          </div>
        </label>`;
      }).join("");
      listEl.querySelectorAll('input[name="dm-agent"]').forEach((radio) => {
        radio.addEventListener("change", () => {
          _dispatchState.selectedAgentId = radio.value;
          listEl.querySelectorAll(".dm-agent-item").forEach((item) => item.classList.toggle("is-selected", item.dataset.agentOption === _dispatchState.selectedAgentId));
          syncDispatchEffortField();
          updateDispatchSubmitState();
        });
      });
    }
    syncDispatchEffortField();
  }
  agentPanel?.classList.toggle("hidden", _dispatchState.assigneeType !== "agent");
}

function updateDispatchAssigneeUi() {
  const isBrain = _dispatchState.assigneeType === "brain";
  _dmEl("dm-choice-brain")?.classList.toggle("is-selected", isBrain);
  _dmEl("dm-choice-agent")?.classList.toggle("is-selected", !isBrain);
  _dmEl("dm-choice-brain")?.setAttribute("aria-pressed", isBrain ? "true" : "false");
  _dmEl("dm-choice-agent")?.setAttribute("aria-pressed", !isBrain ? "true" : "false");
  renderDispatchBrainSection();
  renderDispatchAgentList();
  _dmEl("dm-more-agent-fields")?.classList.toggle("hidden", isBrain);
  _dmEl("dm-more-brain-fields")?.classList.toggle("hidden", !isBrain);
  updateDispatchVerificationUi();
}

function dispatchRequiresVerification() {
  return _dispatchState.mode !== "handoff" && _dispatchState.assigneeType !== "brain";
}

function _clearVerifyBannerError() {
  if (_dispatchState.verifyBannerError) {
    if (_dmEl("dm-error")?.textContent === _dispatchState.verifyBannerError) {
      setDispatchModalError("");
    }
    _dispatchState.verifyBannerError = "";
  }
}

function getDispatchVerificationStatus() {
  const allowEmpty = Boolean(_dmEl("dm-allow-empty-verify")?.checked);
  if (!_dispatchState.verifyModified && _dispatchState.defaultCmds.length > 0) {
    const defaultError = typeof validateVerificationCommandsList === "function"
      ? validateVerificationCommandsList(_dispatchState.defaultCmds)
      : _dispatchState.defaultCmds.some((c) => typeof hasCommandLineBreak === "function" && hasCommandLineBreak(c?.cmd))
        ? t("liveTask.cmdMultilineErr")
        : "";
    if (defaultError) {
      return { commands: null, validCommands: [], error: defaultError, allowEmpty };
    }
    return { commands: _dispatchState.defaultCmds, validCommands: _dispatchState.defaultCmds, error: "", allowEmpty };
  }
  const { commands, error } = collectVerificationCommands(_dmEl("dm-verify-list"), _dispatchState.defaultCmds);
  return { commands, validCommands: Array.isArray(commands) ? commands : [], error, allowEmpty };
}

function updateDispatchVerificationUi() {
  _dmEl("dm-verify-section")?.classList.toggle("hidden", _dispatchState.mode === "handoff");
  if (_dispatchState.mode === "handoff") { _clearVerifyBannerError(); updateDispatchSubmitState(); return; }
  const summaryEl = _dmEl("dm-verify-summary");
  const toggleBtn = _dmEl("btn-dm-toggle-verify");
  if (_dispatchState.assigneeType === "brain") {
    _clearVerifyBannerError();
    if (_dmEl("dm-verify-error")) _dmEl("dm-verify-error").textContent = "";
    if (summaryEl) {
      summaryEl.textContent = t("dm.verifyBrainHint");
      summaryEl.classList.remove("is-missing");
      summaryEl.classList.add("is-brain-hint");
    }
    toggleBtn?.classList.add("hidden");
    _dmEl("dm-verify-editor")?.classList.add("hidden");
    _dmEl("dm-allow-empty-wrap")?.classList.add("hidden");
    updateDispatchSubmitState();
    return;
  }
  summaryEl?.classList.remove("is-brain-hint");
  toggleBtn?.classList.remove("hidden");
  const { validCommands, error } = getDispatchVerificationStatus();
  const hasDefaultInvalid = !_dispatchState.verifyModified && _dispatchState.defaultCmds.length > 0 && Boolean(error);
  const verifyErr = _dmEl("dm-verify-error");
  if (verifyErr) verifyErr.textContent = error || "";
  if (error && !_dispatchState.verifyEditorOpen) {
    setDispatchModalError(error);
    _dispatchState.verifyBannerError = error;
  } else {
    _clearVerifyBannerError();
  }
  if (summaryEl) {
    if (_dispatchState.defaultCmds.length > 0 && !_dispatchState.verifyModified && !error) {
      summaryEl.textContent = t("dm.verifyDefaultSummary", { count: _dispatchState.defaultCmds.length });
      summaryEl.classList.remove("is-missing");
    } else if (hasDefaultInvalid) {
      summaryEl.textContent = t("dm.verifyDefaultInvalid");
      summaryEl.classList.add("is-missing");
    } else if (error) {
      summaryEl.textContent = t("dm.verifyInvalid");
      summaryEl.classList.add("is-missing");
    } else if (validCommands.length > 0) {
      summaryEl.textContent = t("dm.verifyCustomSummary", { count: validCommands.length });
      summaryEl.classList.remove("is-missing");
    } else {
      summaryEl.textContent = t("dm.verifyMissing");
      summaryEl.classList.add("is-missing");
    }
  }
  if (toggleBtn) {
    toggleBtn.textContent = _dispatchState.verifyEditorOpen
      ? t("dm.verifyCollapseBtn")
      : validCommands.length > 0 || hasDefaultInvalid || Boolean(error)
      ? t("dm.verifyEditBtn")
      : t("dm.verifyFillBtn");
  }
  _dmEl("dm-verify-editor")?.classList.toggle("hidden", !_dispatchState.verifyEditorOpen);
  _dmEl("dm-allow-empty-wrap")?.classList.toggle("hidden", validCommands.length > 0 || Boolean(error));
  updateDispatchSubmitState();
}

function updateDispatchSubmitState() {
  const submitBtn = _dmEl("btn-submit-dispatch");
  if (!submitBtn) return;
  let verifyOk = true;
  if (dispatchRequiresVerification()) {
    const { validCommands, error, allowEmpty } = getDispatchVerificationStatus();
    verifyOk = !error && (validCommands.length > 0 || allowEmpty);
  }
  let targetOk = false;
  if (_dispatchState.assigneeType === "brain") {
    const chosen = getDispatchBrainCandidates(_dispatchState.projectId).find((c) => c.agentId === _dispatchState.selectedBrainAgentId);
    targetOk = Boolean(chosen && (_dispatchState.mode === "handoff" || chosen.activated));
  } else {
    targetOk = Boolean(_dispatchState.selectedAgentId);
  }
  submitBtn.disabled = _dispatchState.submitting || !verifyOk || !targetOk;
}

function refreshDispatchModalTexts() {
  renderDispatchBaseFromTask();
  const run = _dispatchState.targetRun;
  const projectId = _dispatchState.projectId;
  const titleEl = _dmEl("dm-modal-title");
  if (titleEl) titleEl.textContent = _dispatchState.mode === "handoff" ? t("dm.titleHandoff") : run ? t("dm.titleInRun") : t("dm.titleDispatch");
  const subEl = _dmEl("dm-modal-subtitle");
  if (subEl) {
    subEl.textContent = run ? t("dm.subtitleRun", { code: run.code || run.id, title: run.title || "" }) : "";
    subEl.classList.toggle("hidden", !run);
  }
  const defaultTimeoutSec = typeof getLiveProjectDefaultTaskTimeoutSec === "function" ? getLiveProjectDefaultTaskTimeoutSec(projectId) : null;
  const defaultTimeoutText = defaultTimeoutSec && typeof formatTaskTimeoutLabel === "function"
    ? t("dm.timeoutDefaultWithValue", { value: formatTaskTimeoutLabel(defaultTimeoutSec) })
    : t("dm.timeoutDefaultPlaceholder");
  if (_dmEl("dm-timeout-min")) _dmEl("dm-timeout-min").placeholder = defaultTimeoutText;
  if (_dmEl("dm-timeout-hint")) _dmEl("dm-timeout-hint").textContent = `${defaultTimeoutText}${t("dm.timeoutHintBody")}`;
  const depSel = _dmEl("dm-depends-on");
  if (depSel) {
    const prevDep = depSel.value || "";
    depSel.innerHTML = `<option value="">${esc(t("dm.dependsOnNone"))}</option>` + (run?.tasks || []).map((tk) => `<option value="${esc(tk.id)}">${esc(tk.code || tk.id)} — ${esc(tk.title)}</option>`).join("");
    depSel.value = prevDep;
  }
  updateDispatchAssigneeUi();
  updateDispatchVerificationUi();
}

function openDispatchModal({ run = null, preselectedAgentId = null, mode = "dispatch", baseFromTask = null } = {}) {
  // F61: new work starts under the project's governing canvas; the Broker refuses it from any other canvas.
  if (!run && typeof projectGoverningOn === "function") {
    const projectId = resolveDispatchProjectId();
    const governing = projectId ? projectGoverningOn(projectId, getActiveCanvas()?.id) : null;
    if (governing && governing.status !== "governing") {
      showToast(governingNoticeText(governing) + t("gov.dispatchBlocked"), "warn");
      return;
    }
  }
  const projectId = resolveDispatchProjectId();
  Object.assign(_dispatchState, {
    open: true, mode: mode === "handoff" ? "handoff" : "dispatch", projectId,
    targetRun: run || null, verifyModified: false, verifyEditorOpen: false, verifyBannerError: "", submitting: false,
    baseFromTask: baseFromTask || null,
  });
  const titleEl = _dmEl("dm-modal-title");
  if (titleEl) titleEl.textContent = _dispatchState.mode === "handoff" ? t("dm.titleHandoff") : run ? t("dm.titleInRun") : t("dm.titleDispatch");
  const subEl = _dmEl("dm-modal-subtitle");
  if (subEl) { subEl.textContent = run ? t("dm.subtitleRun", { code: run.code || run.id, title: run.title || "" }) : ""; subEl.classList.toggle("hidden", !run); }

  const promptInput = _dmEl("dm-prompt");
  if (promptInput) promptInput.value = _dispatchState.mode === "handoff" ? (run?.goal || run?.title || "") : "";
  setDispatchModalError("");
  const moreDetails = _dmEl("dm-more-options");
  if (moreDetails) moreDetails.open = false;

  if (_dmEl("dm-task-type")) _dmEl("dm-task-type").value = "IMPLEMENT";
  if (_dmEl("dm-sandbox")) _dmEl("dm-sandbox").value = "workspace-write";
  for (const id of ["dm-review-task", "dm-review-head", "dm-scope-paths"]) if (_dmEl(id)) _dmEl(id).value = "";
  if (_dmEl("dm-explore")) _dmEl("dm-explore").checked = false;
  if (_dmEl("dm-effort")) _dmEl("dm-effort").value = "";
  if (baseFromTask?.scopePaths?.length && _dmEl("dm-scope-paths")) _dmEl("dm-scope-paths").value = baseFromTask.scopePaths.join(", ");
  renderDispatchBaseFromTask();
  syncDispatchReviewFields();

  const depSel = _dmEl("dm-depends-on");
  if (depSel) {
    depSel.innerHTML = `<option value="">${esc(t("dm.dependsOnNone"))}</option>` + (run?.tasks || []).map((tk) => `<option value="${esc(tk.id)}">${esc(tk.code || tk.id)} — ${esc(tk.title)}</option>`).join("");
    depSel.value = "";
  }

  const defaultTimeoutSec = typeof getLiveProjectDefaultTaskTimeoutSec === "function" ? getLiveProjectDefaultTaskTimeoutSec(projectId) : null;
  const defaultTimeoutText = defaultTimeoutSec && typeof formatTaskTimeoutLabel === "function"
    ? t("dm.timeoutDefaultWithValue", { value: formatTaskTimeoutLabel(defaultTimeoutSec) })
    : t("dm.timeoutDefaultPlaceholder");
  if (_dmEl("dm-timeout-min")) { _dmEl("dm-timeout-min").value = ""; _dmEl("dm-timeout-min").placeholder = defaultTimeoutText; }
  if (_dmEl("dm-timeout-hint")) _dmEl("dm-timeout-hint").textContent = `${defaultTimeoutText}${t("dm.timeoutHintBody")}`;
  if (_dmEl("dm-timeout-error")) _dmEl("dm-timeout-error").textContent = "";

  const defaultAutonomy = document.querySelector('input[name="dm-autonomy"][value="semi"]');
  if (defaultAutonomy) defaultAutonomy.checked = true;
  if (_dmEl("dm-auto-merge")) _dmEl("dm-auto-merge").checked = false;

  _dispatchState.defaultCmds = typeof getLiveProjectDefaultVerificationCommands === "function" ? getLiveProjectDefaultVerificationCommands(projectId) : [];
  if (_dmEl("dm-verify-error")) _dmEl("dm-verify-error").textContent = "";
  if (_dmEl("dm-allow-empty-verify")) _dmEl("dm-allow-empty-verify").checked = false;
  if (_dmEl("dm-verify-list")) _dmEl("dm-verify-list").innerHTML = _dispatchState.defaultCmds.map((cmd, idx) => verificationCommandRowHtml(cmd, idx)).join("");
  const verifyContainer = _dmEl("dm-verify-container");
  if (verifyContainer && !_dispatchState.verifyBound) {
    _dispatchState.verifyBound = true;
    bindVerificationCommandList(verifyContainer, {
      onDirty: () => { _dispatchState.verifyModified = true; setDispatchModalError(""); updateDispatchVerificationUi(); },
    });
  }

  const brainCandidates = getDispatchBrainCandidates(projectId);
  const readyBrain = brainCandidates.find((c) => c.readyForProject) || null;
  if (_dispatchState.mode === "handoff") {
    _dispatchState.assigneeType = "brain";
    _dispatchState.selectedBrainAgentId = (readyBrain || brainCandidates[0])?.agentId || "";
  } else if (preselectedAgentId || baseFromTask) {
    _dispatchState.assigneeType = "agent";
    if (preselectedAgentId) _dispatchState.selectedAgentId = preselectedAgentId;
  } else if (run) {
    if (run.owner_brain_id) {
      _dispatchState.assigneeType = "brain";
      const matched = brainCandidates.find((c) => c.brainId === run.owner_brain_id || c.agentId === run.owner_brain_id);
      _dispatchState.selectedBrainAgentId = (matched || readyBrain || brainCandidates[0])?.agentId || "";
    } else {
      _dispatchState.assigneeType = "agent";
    }
  } else if (readyBrain) {
    _dispatchState.assigneeType = "brain";
    _dispatchState.selectedBrainAgentId = readyBrain.agentId;
  } else {
    _dispatchState.assigneeType = "agent";
  }

  updateDispatchAssigneeUi();
  updateDispatchVerificationUi();
  _dmEl("dispatch-modal")?.classList.remove("hidden");
  promptInput?.focus?.();
}

function closeDispatchModal() {
  Object.assign(_dispatchState, { open: false, targetRun: null, verifyBannerError: "", submitting: false });
  setDispatchModalError("");
  _dmEl("dispatch-modal")?.classList.add("hidden");
}

async function _cleanupEmptyRunQuietly(runId) {
  if (!runId) return;
  try {
    await apiFetch(`/api/live/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST", body: JSON.stringify({ reason: "Cancelled empty run after task dispatch failed" }) });
    await apiFetch(`/api/live/runs/${encodeURIComponent(runId)}/archive`, { method: "POST", body: JSON.stringify({ archived: true }) });
  } catch { /* best-effort cleanup */ }
}

function _dmFail(msg, toastMsg = msg) {
  setDispatchModalError(msg);
  if (typeof showToast === "function") showToast(toastMsg, "warn");
}

async function submitDispatchModal() {
  if (_dispatchState.submitting) return;
  setDispatchModalError("");
  const projectId = _dispatchState.projectId || resolveDispatchProjectId();
  const canvas = typeof getActiveCanvas === "function" ? getActiveCanvas() : null;
  const targetRun = _dispatchState.targetRun;
  const { title, goal } = parseDispatchPrompt(_dmEl("dm-prompt")?.value || "");

  if (_dispatchState.mode !== "handoff" && !title) return _dmFail(t("dm.errPromptRequired"), t("dm.errPromptRequiredToast"));

  let commands = [];
  let allowEmptyVerification = false;
  if (dispatchRequiresVerification()) {
    if (_dmEl("dm-verify-error")) _dmEl("dm-verify-error").textContent = "";
    const status = getDispatchVerificationStatus();
    if (status.error) { if (_dmEl("dm-verify-error")) _dmEl("dm-verify-error").textContent = status.error; return _dmFail(status.error); }
    commands = status.validCommands;
    if (commands.length === 0) {
      if (!status.allowEmpty) return _dmFail(t("dm.errVerifyRequired"));
      allowEmptyVerification = true;
    }
  }

  if (_dispatchState.assigneeType === "brain") {
    const chosen = getDispatchBrainCandidates(projectId).find((c) => c.agentId === _dispatchState.selectedBrainAgentId);
    if (!chosen) return _dmFail(t("dm.errSelectBrain"), t("dm.errSelectBrainToast"));
    if (_dispatchState.mode !== "handoff" && !chosen.activated) return _dmFail(t("dm.errBrainInactive"), t("dm.errBrainInactiveToast"));

    _dispatchState.submitting = true;
    updateDispatchSubmitState();
    let unstartedConversationId = null;
    try {
      if (targetRun) {
        const sameOwner = targetRun.owner_brain_id && targetRun.owner_brain_id === chosen.brainId && _dispatchState.mode !== "handoff";
        if (sameOwner) {
          await apiFetch(`/api/live/brains/${encodeURIComponent(chosen.brainId)}/messages`, { method: "POST", body: JSON.stringify({ project_id: projectId, run_id: targetRun.id, text: goal }) });
        } else {
          await apiFetch(`/api/live/runs/${encodeURIComponent(targetRun.id)}/owner`, { method: "POST", body: JSON.stringify({ brain_id: chosen.brainId }) });
        }
        closeDispatchModal();
        if (typeof refreshLiveSnapshot === "function") await refreshLiveSnapshot({ silent: true });
        if (typeof showToast === "function") showToast(sameOwner ? t("dm.toastBrainSentMsg", { brainId: chosen.brainId }) : t("dm.toastBrainHandoff", { run: targetRun.code || targetRun.id, brainId: chosen.brainId }), "success");
        return;
      }
      const autonomy = document.querySelector('input[name="dm-autonomy"]:checked')?.value || "semi";
      const autoMerge = Boolean(_dmEl("dm-auto-merge")?.checked);
      if (typeof saveNow === "function") await saveNow();
      // F54 (docs/14 §6): work handed to a Brain goes through a conversation, so its plan, progress and reviews show
      // up there and the operator can keep talking to the Brain about it.
      const conv = await apiFetch("/api/live/conversations", {
        method: "POST",
        body: JSON.stringify({
          project_id: projectId, brain_id: chosen.agentId, title: title || null, autonomy,
          ...(canvas?.id ? { canvas_id: canvas.id } : {}),  // F61: on the canvas the operator is looking at
        }),
      });
      unstartedConversationId = conv.conversation_id;
      const res = await apiFetch(`/api/live/conversations/${encodeURIComponent(conv.conversation_id)}/start`, {
        method: "POST",
        body: JSON.stringify({ goal, title: title || null, auto_merge_low_risk: autoMerge }),
      });
      unstartedConversationId = null;
      closeDispatchModal();
      if (typeof refreshLiveSnapshot === "function") await refreshLiveSnapshot({ silent: true });
      if (typeof focusChatConversation === "function") focusChatConversation(conv.conversation_id);
      else if (typeof renderAll === "function") renderAll();
      if (typeof showToast === "function") showToast(t("dm.toastBrainDispatched", { brainId: res?.run?.owner_brain_id || chosen.brainId, runId: res?.run?.run_id || "" }), "success");
    } catch (err) {
      // The start was refused: archive the empty conversation it would have run in, as the agent path drops its run.
      if (unstartedConversationId) {
        await apiFetch(`/api/live/conversations/${encodeURIComponent(unstartedConversationId)}/archive`, { method: "POST" }).catch(() => null);
      }
      _dispatchState.submitting = false;
      updateDispatchSubmitState();
      setDispatchModalError(err.message || t("dm.errDispatchFailed"));
      if (typeof showToast === "function") showToast(t("dm.toastDispatchFailed", { message: err.message }), "error");
    }
    return;
  }

  const targetAgent = (_dispatchState.selectedAgentId || "").trim();
  if (!targetAgent) return _dmFail(t("dm.errSelectAgent"));
  if (title.length < 3) return _dmFail(t("dm.errTitleTooShort"), t("dm.errTitleTooShortToast"));

  const taskType = _dmEl("dm-task-type")?.value || "IMPLEMENT";
  const sandboxMode = _dmEl("dm-sandbox")?.value || "workspace-write";
  const depId = _dmEl("dm-depends-on")?.value?.trim() || "";
  const reviewOf = dispatchReviewOf(taskType);
  if (reviewOf === false) return;

  if (_dmEl("dm-timeout-error")) _dmEl("dm-timeout-error").textContent = "";
  const { timeoutSec, error: timeoutError } = typeof parseTaskExecutionTimeoutMin === "function"
    ? parseTaskExecutionTimeoutMin(_dmEl("dm-timeout-min")?.value ?? "") : { timeoutSec: null, error: "" };
  if (timeoutError) { if (_dmEl("dm-timeout-error")) _dmEl("dm-timeout-error").textContent = timeoutError; return _dmFail(timeoutError); }

  const scopePaths = parseDispatchScopePaths(_dmEl("dm-scope-paths")?.value || "");
  const taskPayload = {
    title, target_agent: targetAgent, task_type: taskType, sandbox_mode: sandboxMode,
    objective_summary: goal, verification: { commands }, depends_on: depId ? [depId] : [],
  };
  if (scopePaths.length > 0) taskPayload.scope = { paths: scopePaths };
  if (reviewOf) taskPayload.review_of = reviewOf;
  if (_dmEl("dm-explore")?.checked && DISPATCH_EXPLORE_TYPES.includes(taskType) && sandboxMode !== "read-only") taskPayload.explore = true;
  if (_dispatchState.baseFromTask) taskPayload.base_from_task = _dispatchState.baseFromTask.id;
  if (_dmEl("dm-effort")?.value) taskPayload.reasoning_effort = _dmEl("dm-effort").value;
  if (timeoutSec !== null) taskPayload.execution_limits = { timeout_sec: timeoutSec };
  if (allowEmptyVerification) taskPayload.allow_empty_verification = true;

  _dispatchState.submitting = true;
  updateDispatchSubmitState();
  let createdRunId = null;
  try {
    let runId = targetRun?.id || null;
    if (!runId) {
      if (typeof saveNow === "function") await saveNow();
      const runRes = await apiFetch("/api/live/runs", {
        method: "POST",
        body: JSON.stringify({ canvas_id: canvas?.id || null, project_id: projectId, title, goal, auto_merge_low_risk: Boolean(_dmEl("dm-auto-merge")?.checked), brain_agent_id: null, scaffold_smoke_dag: false }),
      });
      runId = runRes?.run?.run_id;
      createdRunId = runId;
    }
    const res = await apiFetch(`/api/live/runs/${encodeURIComponent(runId)}/tasks`, { method: "POST", body: JSON.stringify(taskPayload) });
    closeDispatchModal();
    if (typeof refreshLiveSnapshot === "function") await refreshLiveSnapshot({ silent: true });
    // A new run opens in run mode, wherever the dispatch started (B122 ②); a task added to a run stays where it was.
    if (createdRunId && typeof focusRunInRunMode === "function") focusRunInRunMode(createdRunId);
    else if (typeof renderAll === "function") renderAll();
    if (typeof showToast === "function") {
      showToast(t("dm.toastTaskDispatched", { taskId: res?.task?.task_id || "", agent: targetAgent }), "success");
      for (const item of res?.dag?.scope_overlaps || res?.scope_overlaps || []) {
        if (item && item.same_run === false) {
          showToast(t("dm.toastScopeOverlap", { runId: item.other_run_id, owner: item.other_run_owner || "operator", taskId: item.other_task_id }), "warn");
        }
      }
    }
  } catch (err) {
    if (createdRunId) await _cleanupEmptyRunQuietly(createdRunId);
    _dispatchState.submitting = false;
    updateDispatchSubmitState();
    setDispatchModalError(err.message || t("dm.errDispatchFailed"));
    if (typeof showToast === "function") showToast(t("dm.toastDispatchFailed", { message: err.message }), "error");
  }
}

function bindDispatchModalEvents() {
  if (_dispatchState.eventsBound) return;
  _dispatchState.eventsBound = true;
  _dmEl("btn-close-dispatch")?.addEventListener("click", closeDispatchModal);
  _dmEl("btn-cancel-dispatch")?.addEventListener("click", closeDispatchModal);
  _dmEl("btn-submit-dispatch")?.addEventListener("click", submitDispatchModal);
  _dmEl("dispatch-modal")?.addEventListener("click", (e) => { if (e.target?.id === "dispatch-modal") closeDispatchModal(); });
  _dmEl("dm-choice-brain")?.addEventListener("click", () => { _dispatchState.assigneeType = "brain"; updateDispatchAssigneeUi(); });
  _dmEl("dm-choice-agent")?.addEventListener("click", () => { _dispatchState.assigneeType = "agent"; updateDispatchAssigneeUi(); });
  _dmEl("dm-brain-select")?.addEventListener("change", (e) => { _dispatchState.selectedBrainAgentId = e.target.value; renderDispatchBrainSection(); updateDispatchSubmitState(); });
  _dmEl("btn-dm-toggle-verify")?.addEventListener("click", () => {
    _dispatchState.verifyEditorOpen = !_dispatchState.verifyEditorOpen;
    if (_dispatchState.verifyEditorOpen) {
      const listEl = _dmEl("dm-verify-list");
      const hasRows = listEl && [...(listEl.children || [])].some((el) => el.classList?.contains("post-merge-command"));
      if (listEl && !hasRows && typeof verificationCommandRowHtml === "function") listEl.insertAdjacentHTML("beforeend", verificationCommandRowHtml({}, ""));
    }
    updateDispatchVerificationUi();
  });
  _dmEl("dm-allow-empty-verify")?.addEventListener("change", updateDispatchSubmitState);
  _dmEl("dm-task-type")?.addEventListener("change", syncDispatchReviewFields);
  _dmEl("dm-sandbox")?.addEventListener("change", syncDispatchExploreField);
  _dmEl("dm-timeout-min")?.addEventListener("input", () => { if (_dmEl("dm-timeout-error")) _dmEl("dm-timeout-error").textContent = ""; });
}
