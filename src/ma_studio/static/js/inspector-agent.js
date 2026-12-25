/* Topology Studio · Agent card inspector. Classic script sharing the global scope; load order is set in index.html. */

function _findAgentSessionTarget(agent, liveBrain) {
  if (liveBrain && !liveBrain.revoked_at) return { brain_id: liveBrain.brain_id };
  const runs = typeof getCanvasRuns === "function" ? getCanvasRuns() : (appState.live?.mappedRuns || []);
  const projectId = appState.live?.projectId || (typeof getCanvasLiveProjectId === "function" ? getCanvasLiveProjectId(getActiveCanvas()) : null);
  let fallback = null;
  for (const run of runs) {
    for (const task of run.tasks || []) {
      if (task.assignee_agent_id !== agent.id && task.target_agent !== agent.id) continue;
      const target = { project_id: run.project_id || projectId, task_id: task.id };
      if (!target.project_id || !target.task_id) continue;
      if (task.status === "RUNNING") return target;
      if (!fallback) fallback = target;
    }
  }
  return fallback;
}

function _renderAgentQuotaBarHtml(agentId) {
  if (typeof resolveAgentLiveExecutor !== "function" || typeof accountForExecutor !== "function") return "";
  const executor = resolveAgentLiveExecutor(agentId);
  const account = executor ? accountForExecutor(executor) : null;
  if (!account) return "";
  if (account.auth_mode === "api") {
    return `<div id="agent-quota-summary" class="inspector-quota-box"><div class="inspector-quota-head"><span>${esc(t("inspAgent.accountType"))}</span><strong>${esc(t("cards.apiAccountLabel"))}</strong></div></div>`;
  }
  if (account.auth_mode !== "subscription") return "";
  const { minPercent, colorClass, windows } = computeAccountQuotaSummary(account);
  const isClaudeEmpty = minPercent === null && typeof isClaudeCodeExecutor === "function" && isClaudeCodeExecutor(executor);
  const isBrainEmpty = isClaudeEmpty && typeof isBrainRoleAgent === "function" && isBrainRoleAgent(agentId);
  const labelText =
    minPercent === null
      ? isBrainEmpty
        ? t("cards.claudeBrainEmptyQuotaLabel")
        : isClaudeEmpty
        ? t("cards.claudeEmptyQuotaLabel")
        : t("cards.remainingUnknown")
      : t("cards.remainingPct", { pct: Math.round(minPercent) });
  const nowMs = Date.now();
  const nextReset = (windows || []).filter((w) => w.resets_at && Date.parse(w.resets_at) > nowMs).sort((a, b) => Date.parse(a.resets_at) - Date.parse(b.resets_at))[0];
  const resetHint = nextReset && typeof formatRelativeFuture === "function" ? t("inspAgent.resetHint", { rel: formatRelativeFuture(nextReset.resets_at, nowMs) }) : "";
  const barHtml = minPercent !== null ? `<div class="inspector-quota-bar" role="progressbar" aria-valuenow="${Math.round(minPercent)}" aria-valuemin="0" aria-valuemax="100"><div class="inspector-quota-fill ${esc(colorClass)}" style="width:${Math.max(0, Math.min(100, Math.round(minPercent)))}%"></div></div>` : "";
  const hints = [resetHint, sharedAccountNote(executor)].filter(Boolean);
  return `<div id="agent-quota-summary" class="inspector-quota-box"><div class="inspector-quota-head"><span>${esc(t("inspAgent.quotaRemaining"))}</span><strong>${esc(labelText)}</strong></div>${barHtml}${hints.map((hint) => `<div class="muted text-xs">${esc(hint)}</div>`).join("")}</div>`;
}

async function revokeLiveBrain(brainId, agent) {
  if (!brainId || !confirm(t("inspAgent.revokeConfirm", { id: brainId }))) return;
  try {
    const revoked = await apiFetch(`/api/live/brains/${encodeURIComponent(brainId)}/revoke`, { method: "POST" });
    if (agent) agent.brain_ready = false;
    await saveNow();
    await refreshLiveSnapshot({ silent: true });
    renderAll({ forceInspector: true });
    showToast(t("inspAgent.revokedToast", { id: brainId }), "warn");
    for (const cleanup of revoked.cleanups || []) reportBrainCleanup(cleanup);
  } catch (err) {
    showToast(t("inspAgent.revokeFailedToast", { message: err.message }), "error");
  }
}

/** B178: the machine removes the entry activation wrote into the CLI's configuration; say how that ended. */
async function reportBrainCleanup({ diag_id: diagId, node_id: nodeId }) {
  let diag = null;
  for (let tick = 0; tick < 20; tick += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    try {
      diag = await apiFetch(`/api/live/diagnostics/${encodeURIComponent(diagId)}`);
    } catch {
      continue;
    }
    if (diag.status === "PASSED" || diag.status === "FAILED") break;
  }
  if (diag?.status === "PASSED") showToast(t("inspAgent.revokeCleanedToast", { node: nodeId }), "success");
  else if (diag?.status === "FAILED") {
    const reason = (diag.result?.checks || []).find((check) => !check.passed)?.detail || diag.result?.summary || "";
    showToast(t("inspAgent.revokeCleanupFailedToast", { node: nodeId, reason }), "error");
  } else showToast(t("inspAgent.revokeCleanupWaitingToast", { node: nodeId }), "warn");
}

/* B76: the account label the operator gave this executor, from the node's stored configuration. */
function configuredAccountLabel(worker) {
  const node = (appState.nodeHub.nodes || []).find((n) => n.node_id === worker?.node_id);
  return (node?.configured_executors || []).find((e) => e.agent_id === worker?.agent_id)?.account_label || "";
}

/** Agents whose last model or effort change did not reach their Worker: the canvas has it, the Agent does not. */
const modelSyncErrors = new Map(); // agentId -> why

function modelSyncErrorHtml(agentId) {
  const message = modelSyncErrors.get(agentId);
  return message ? `<div class="model-sync-error text-xs" role="alert"><span>${esc(t("inspAgent.modelNotSent", { message }))}</span>
    <button type="button" id="btn-retry-model-sync" class="btn btn-secondary btn-xs">${esc(t("inspAgent.modelSendRetry"))}</button></div>` : "";
}

/** An ACP agent offers other effort levels per model; after a change, wait for its Worker to read them. */
async function showAcpEffortsWhenRead(agentId, nodeId, model) {
  for (let tick = 0; tick < 15; tick += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1500));
    if (appState.selection?.id !== agentId) return;
    await refreshLiveSnapshot({ silent: true });
    const worker = (appState.live.workers || []).find((w) => w.agent_id === agentId && w.node_id === nodeId);
    if (!worker || (worker.model_hint || "") !== model || !Array.isArray(worker.effort_levels)) continue;
    if (appState.selection?.id === agentId) renderInspector();
    return;
  }
}

function renderAgentInspector(titleEl, bodyEl, agent, placed, canvas) {
  titleEl.textContent = `Agent · ${agent.name}`;
  const effSt = getEffectiveAgentStatus(agent);
  const st = effSt.state || "IDLE";

  const roleInfo = getCanvasAgentRoleInfo(agent);
  const promptRole = roleInfo.isBrain ? "brain" : "executor";
  const canvasAgentsForBrain = getCanvasAgentsOnActive();
  const matchedBrainWorkers = (appState.live.workers || []).filter(
    (w) => mapAgentIdToCanvasAgentId(w.agent_id, canvasAgentsForBrain) === agent.id
  );
  const liveBrainWorker = matchedBrainWorkers[0] || null;
  const brainNodeId = liveBrainWorker?.node_id || "";
  const brainAgentId = liveBrainWorker?.agent_id || agent.id;
  const liveBrain = liveBrainForAgent(agent);
  const isBrainSection = Boolean(roleInfo.isBrain || agent.role === "brain" || liveBrain);
  const isBrainActive = Boolean(liveBrain && !liveBrain.revoked_at);
  const isBrainStalled = Boolean(isBrainActive && liveBrain.stalled);
  const providerType = resolveAgentProviderType(agent, liveBrainWorker);
  const productLabel = typeof formatAgentProductLabel === "function" ? formatAgentProductLabel(agent, liveBrainWorker) : providerType;
  const hostWorkerId = typeof resolveAgentWorkerNodeId === "function" ? resolveAgentWorkerNodeId(agent) : brainNodeId;
  const metaLine = [productLabel, hostWorkerId].filter(Boolean).join(" · ");
  const taskEntries = typeof computeExecutionOverlay === "function" ? (computeExecutionOverlay()?.agentTasksMap?.get(agent.id) || []) : [];
  const stalledStatusText = isBrainStalled && typeof formatBrainStalledStatus === "function"
    ? formatBrainStalledStatus(liveBrain, { agent })
    : "";
  const statusDisplayText = stalledStatusText || (typeof formatAgentStatusSummary === "function" ? formatAgentStatusSummary(agent, liveBrainWorker, taskEntries).text : "") || AGENT_STATE_LABELS[st] || t("common.unknown");
  const statusDotState = isBrainStalled ? "STALLED" : st;
  const statusDotTitle = stalledStatusText || getAgentStatusDotTitle(agent, effSt);
  const quotaHtml = _renderAgentQuotaBarHtml(agent.id);
  const sessionTarget = _findAgentSessionTarget(agent, liveBrain);
  const wakeBtnHtml = isBrainStalled
    ? `<button id="btn-wake-brain-summary" type="button" class="btn btn-inbox-primary btn-sm" data-wake-brain="${esc(liveBrain.brain_id)}" ${appState.live.connected ? "" : "disabled"}>${esc(t("inbox.action.wake_brain"))}</button>`
    : "";
  const brainSummaryBtnHtml = !isBrainSection ? "" : isBrainActive
    ? `${wakeBtnHtml}<button id="btn-revoke-brain" type="button" class="btn btn-danger btn-sm">${esc(t("inspAgent.revokeBrainBtn"))}</button><button id="btn-open-brain-chat" type="button" class="btn btn-secondary btn-sm">${esc(t("inspAgent.openBrainChatBtn"))}</button>`
    : `<button id="btn-activate-brain" type="button" class="btn btn-secondary btn-sm">${esc(t("inspAgent.activateBrainBtn"))}</button>`;
  const agentIcon = typeof agentIconForAgent === "function" ? agentIconForAgent(agent, liveBrainWorker) : "";
  const modelFieldsHtml = (() => {
    const liveModels = liveBrainWorker?.available_models || [];
    const allowsCustomModel = !liveModels.length || liveBrainWorker?.models_exhaustive === false;
    const presets = PROVIDER_MODEL_PRESETS[agent.provider?.type] || [];
    const mergedModels = liveModels.length ? Array.from(new Set(liveModels)) : Array.from(new Set(presets));
    const rawCurModel = (agent.provider?.model_hint ?? liveBrainWorker?.model_hint ?? "").trim();
    const curModel =
      !liveModels.length && typeof sanitizeModelHint === "function"
        ? sanitizeModelHint(rawCurModel, {
            binary: liveBrainWorker?.binary,
            executorType: liveBrainWorker?.executor_type,
            providerType: agent.provider?.type,
          })
        : rawCurModel;
    const savedEffort = (agent.provider?.reasoning_effort ?? liveBrainWorker?.reasoning_effort ?? "").trim();
    const isAcp = providerType === "acp";
    const acpLevels = isAcp ? acpEffortLevels(liveBrainWorker, curModel) : null;
    const curEffort = effectiveEffort(providerType, savedEffort, acpLevels);
    const invalidEffort = !isAcp && savedEffort && !curEffort;
    const acpEffortNote = !isAcp ? "" : !acpLevels ? t("inspAgent.effortNotRead") : !acpLevels.length ? t("inspAgent.effortNone")
      : savedEffort && !curEffort ? t("inspAgent.effortNotOffered", { effort: savedEffort }) : "";
    const unlistedModel = Boolean(curModel) && !mergedModels.includes(curModel);
    const isCustomModel = allowsCustomModel && unlistedModel;
    const invalidModel = !allowsCustomModel && unlistedModel;
    // An ACP agent lists its models from a throwaway session on its Worker; the operator can ask for that again.
    const canRefreshModels = liveBrainWorker?.executor_type === "acp" && liveBrainWorker?.node_status !== "OFFLINE";
    const defaultModel = String(liveBrainWorker?.default_model || "").trim();
    const modelsDetail = String(liveBrainWorker?.models_detail || "").trim();
    return `
      <div class="form-row">
        <div class="form-group">
          <label class="form-label" for="sel-model-hint" title="${esc(liveModels.length ? t("inspAgent.modelsReported", { count: liveModels.length }) : t("inspAgent.modelsPending"))}">${esc(t("inspAgent.modelLabel"))}</label>
          <select id="sel-model-hint" class="select"${invalidModel ? ' aria-invalid="true" aria-describedby="model-hint-error" style="color:var(--danger-ink)"' : ""}>
            ${invalidModel ? `<option value="${esc(curModel)}" selected disabled>${esc(curModel)}</option>` : ""}
            <option value="" ${!curModel ? "selected" : ""}>${esc(defaultModel ? t("inspAgent.modelDefaultNamed", { model: defaultModel }) : t("effort.default"))}</option>
            ${mergedModels
              .map((m) => `<option value="${esc(m)}" ${curModel === m ? "selected" : ""}>${esc(m)}</option>`)
              .join("")}
            ${allowsCustomModel ? `<option value="__custom__" ${isCustomModel ? "selected" : ""}>${esc(t("inspAgent.modelCustomOpt"))}</option>` : ""}
          </select>
          ${invalidModel ? `<div id="model-hint-error" class="text-xs" style="color:var(--danger-ink)">${esc(t("inspAgent.modelUnavailable"))}</div>` : ""}
          ${modelsDetail ? `<div id="models-detail" class="text-xs" style="margin-top:4px;color:var(--warn-ink)">${esc(t("inspAgent.modelsProbeFailed", { reason: modelsDetail }))}</div>` : ""}
          ${canRefreshModels ? `<button id="btn-refresh-models" type="button" class="btn btn-ghost btn-xs" style="margin-top:4px" title="${esc(t("inspAgent.refreshModelsTitle"))}">${esc(t("inspAgent.refreshModelsBtn"))}</button>` : ""}
          ${allowsCustomModel ? `<input id="inp-model-custom" class="input ${isCustomModel ? "" : "hidden"}" style="margin-top:5px" value="${esc(isCustomModel ? curModel : "")}" placeholder="${esc(t("inspAgent.modelCustomPlaceholder"))}" />` : ""}
        </div>
        <div class="form-group">
          <label class="form-label" for="inp-reasoning-effort">${esc(t("inspAgent.effortLabel"))}</label>
          ${isAcp && !acpLevels?.length ? "" : `<select id="inp-reasoning-effort" class="select"${invalidEffort ? ' aria-invalid="true" aria-describedby="effort-error" style="color:var(--danger-ink)"' : ""}>
            ${invalidEffort ? `<option value="${esc(savedEffort)}" selected disabled>${esc(savedEffort)}</option>` : ""}
            ${effortOptionsFor(providerType, acpLevels).map(
              (o) => `<option value="${o.value}" ${!invalidEffort && curEffort === o.value ? "selected" : ""}>${esc(o.label)}</option>`
            ).join("")}
          </select>`}
          ${invalidEffort ? `<div id="effort-error" class="text-xs" style="color:var(--danger-ink)">${esc(t("inspAgent.effortUnavailable", { cli: productLabel, effort: savedEffort }))}</div>` : ""}
          ${acpEffortNote ? `<div id="acp-effort-note" class="muted text-xs">${esc(acpEffortNote)}</div>` : ""}
        </div>
      </div>
    `;
  })();
  const quickHtml = `
    <div class="inspector-quick">
        ${modelFieldsHtml}
        <div id="model-sync-slot">${modelSyncErrorHtml(agent.id)}</div>
        <div class="form-group">
          <label class="form-label" for="sel-agent-role">${esc(t("inspAgent.roleShort"))}</label>
          <select id="sel-agent-role" class="select">
            <option value="auto" ${roleInfo.explicitRole === "auto" ? "selected" : ""}>${esc(t("inspAgent.roleOptAuto"))}</option>
            <option value="brain" ${roleInfo.explicitRole === "brain" ? "selected" : ""}>${esc(t("inspAgent.roleOptBrain"))}</option>
            <option value="worker" ${roleInfo.explicitRole === "worker" ? "selected" : ""}>${esc(t("inspAgent.roleOptWorker"))}</option>
          </select>
        </div>
        ${promptSummaryHtml(agent, placed)}
    </div>`;
  const summaryHtml = `
    <div class="inspector-summary">
      <div class="inspector-summary-head"><div class="inspector-summary-name">${agentIcon}${esc(agent.name)}</div>${metaLine ? `<div class="inspector-summary-meta">${esc(metaLine)}</div>` : ""}</div>
      <div class="inspector-summary-status${isBrainStalled ? " is-stalled" : ""}"><span class="status-dot status-${esc(statusDotState)}" title="${esc(statusDotTitle)}"></span><span>${esc(statusDisplayText)}</span></div>
      ${quotaHtml}
      <div class="inspector-summary-actions">
        <button id="btn-agent-dispatch" type="button" class="btn btn-primary btn-sm" ${appState.live.connected ? "" : "disabled"}>${esc(t("inspAgent.dispatchBtn"))}</button>
        <button id="btn-agent-open-session" type="button" class="btn btn-secondary btn-sm" ${sessionTarget && appState.live.connected ? "" : "disabled"} title="${esc(sessionTarget ? t("inspAgent.openSessionTitle") : t("inspAgent.noSessionTitle"))}">${esc(t("inspAgent.openSessionBtn"))}</button>
        ${brainSummaryBtnHtml}
      </div>
      ${brainNewIdNoteHtml(agent)}
    </div>`;

  const brainCardHtml = `
      <div class="info-card" style="border-left:3px solid ${roleInfo.brainReady ? "var(--ok)" : "var(--brain)"}">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px">
          <span class="form-label" style="margin:0">${esc(t("inspAgent.roleLabel"))}</span>
          <span class="pill ${roleInfo.brainReady ? "pill-brain-ready" : "pill-brain"}">${esc(roleInfo.brainReady ? t("inspAgent.roleBrainReady") : roleInfo.isBrain ? t("inspAgent.roleBrainPending") : t("inspAgent.roleExecutor"))}</span>
        </div>
        <div class="text-xs muted" style="margin-bottom:7px;line-height:1.5">
          ${esc(t("inspAgent.teammatesLabel"))}<code>${roleInfo.downstreamIds.length ? esc(roleInfo.downstreamIds.join(", ")) : esc(t("inspAgent.teammatesEmpty"))}</code>
        </div>
        ${brainIdentityHtml(liveBrainForAgent(agent), agent)}
        <div class="form-row" style="margin-bottom:6px">
          <div class="form-group">
            <label class="form-label">${esc(t("inspAgent.brainScopeLabel"))}</label>
            <select id="sel-brain-scope" class="select">
              <option value="user" ${agent.brain_scope !== "project" ? "selected" : ""}>${esc(t("inspAgent.brainScopeUser"))}</option>
              <option value="project" ${agent.brain_scope === "project" ? "selected" : ""}>${esc(t("inspAgent.brainScopeProject"))}</option>
            </select>
          </div>
          <div class="form-group">
            <label class="form-label">${esc(t("inspAgent.brainDirLabel"))}</label>
            <input id="inp-brain-dir" class="input" placeholder="/home/you/project" value="${esc(agent.brain_dir || "")}" />
          </div>
        </div>
        ${!isBrainSection ? `<div class="action-row"><button id="btn-activate-brain" type="button" class="btn btn-secondary btn-xs">${esc(t("inspAgent.activateBrainFullBtn"))}</button></div>` : ""}
        ${
          appState.nodeHub.activeDiag?.kind === "provision_brain" && appState.nodeHub.activeDiag?.status === "PASSED"
            ? `<div class="text-xs" style="margin-top:6px;padding:6px 8px;border-radius:6px;background:var(--ok-bg);border:1px solid var(--ok-line);color:var(--ok-ink);line-height:1.5">
                ${t("inspAgent.provisionNextStep")}
              </div>`
            : ""
        }
        ${
          appState.nodeHub.activeDiag?.kind === "provision_brain"
            ? `<div style="margin-top:8px">${renderDiagnosticResultCard(appState.nodeHub.activeDiag)}</div>`
            : ""
        }
      </div>
    `;

  const fullHtml = `
    ${summaryHtml}
    ${quickHtml}
    <details id="inspector-advanced-config" class="inspector-advanced">
      <summary class="inspector-advanced-summary">${esc(t("insp.advancedConfig"))}</summary>
      <div class="inspector-advanced-body">
    ${brainCardHtml}

    <div class="form-row">
      <div class="form-group">
        <label class="form-label">${esc(t("inspAgent.nameLabel"))}</label>
        <input id="inp-name" class="input" value="${esc(agent.name)}" />
      </div>
      <div class="form-group">
        <label class="form-label">${esc(t("inspAgent.depthLabel"))}</label>
        <select id="inp-depth" class="select">
          <option value="2" ${agent.visibility_depth === "2" ? "selected" : ""}>${esc(t("inspAgent.depth2"))}</option>
          <option value="1" ${agent.visibility_depth === "1" ? "selected" : ""}>${esc(t("inspAgent.depth1"))}</option>
          <option value="full" ${agent.visibility_depth === "full" ? "selected" : ""}>${esc(t("inspAgent.depthFull"))}</option>
        </select>
      </div>
    </div>

    <div class="form-row">
      <div class="form-group">
        <label class="form-label">Agent Provider</label>
        <select id="inp-provider" class="select">
          ${(() => {
            const effProvider = providerType;
            const providerOptions =
              effProvider && !PROVIDER_OPTIONS.includes(effProvider)
                ? [...PROVIDER_OPTIONS, effProvider]
                : PROVIDER_OPTIONS;
            return providerOptions
              .map((p) => `<option value="${esc(p)}" ${effProvider === p ? "selected" : ""}>${esc(p)}</option>`)
              .join("");
          })()}
        </select>
      </div>
      <div class="form-group">
        <label class="form-label">${esc(t("inspAgent.connectorLabel"))}</label>
        <select id="inp-connector" class="select">
          ${CONNECTOR_OPTIONS.map((c) => `<option value="${c}" ${agent.connector?.type === c ? "selected" : ""}>${c}</option>`).join("")}
        </select>
      </div>
    </div>

    <div class="form-group">
      <label class="form-label" for="inp-agent-concurrency">${esc(t("inspAgent.concurrencyLabel"))}</label>
      <input id="inp-agent-concurrency" class="input" type="number" min="1" max="16" step="1" value="${esc(String(liveBrainWorker?.max_concurrency ?? agent.max_concurrency ?? 1))}" />
    </div>
    ${liveBrainWorker?.node_id ? `<div class="form-group">
      <label class="form-label" for="inp-agent-account-label">${esc(t("inspAgent.accountLabelLabel"))}</label>
      <input id="inp-agent-account-label" class="input" maxlength="64" placeholder="${esc(t("inspAgent.accountLabelPlaceholder"))}" value="${esc(configuredAccountLabel(liveBrainWorker))}" />
      <div class="muted text-xs" style="margin-top:4px">${esc(t("inspAgent.accountLabelHint"))}</div>
    </div>` : ""}
    <div class="form-row">
      <div class="form-group">
        <label class="form-label">${esc(t("inspAgent.probeTargetLabel"))}</label>
        <input id="inp-probe-target" class="input" value="${esc(agent.connector?.probe_target || agent.connector?.endpoint || "")}" />
      </div>
      <div class="form-group">
        <label class="form-label">${esc(t("inspAgent.credRefLabel"))}</label>
        <input id="inp-cred" class="input" value="${esc(agent.connector?.credential_ref || "")}" />
      </div>
    </div>

    <div class="form-group">
      <label class="form-label">${esc(t("inspAgent.deliveryLabel"))}</label>
      <div class="muted text-xs" style="line-height:1.6">${esc(topologyDeliveryText(agent))}</div>
      ${roleInfo.isBrain ? `<div class="action-row" style="margin-top:6px"><button id="btn-sync-single" type="button" class="btn btn-secondary btn-xs">${esc(t("inspAgent.previewInstructions"))}</button></div>` : ""}
    </div>

    <div class="form-group">
      <label class="form-label">${esc(t("inspAgent.summaryHintLabel"))}</label>
      <input id="inp-summary-hint" class="input" value="${esc(agent.summary_hint || "")}" />
    </div>

    <div class="info-card">
      <div class="form-label">${esc(t("inspAgent.probeDiagTitle"))}</div>
      <div class="text-xs muted" style="line-height:1.6">
        <div>${t("inspAgent.nodeAndBrokerAgent", { node: esc(brainNodeId || t("inspAgent.nodeUnmatched")), agent: esc(liveBrainWorker?.agent_id || t("inspAgent.nodeUnmatched")) })}</div>
        <div>${esc(t("inspAgent.healthStatus"))}<strong>${esc(liveBrainWorker?.health || t("common.unknown"))}</strong> ${esc(liveBrainWorker?.health_detail || "")}</div>
      </div>
      <div class="action-row" style="margin-top:8px">
        <button id="btn-probe-one" type="button" class="btn btn-secondary btn-xs">${esc(t("inspAgent.probeOneBtn"))}</button>
        <button id="btn-insp-ping" type="button" class="btn btn-secondary btn-xs" ${liveBrainWorker ? "" : "disabled"}>${esc(t("inspAgent.pingBtn"))}</button>
        <button id="btn-insp-probe" type="button" class="btn btn-secondary btn-xs" ${liveBrainWorker ? "" : "disabled"}>${esc(t("inspAgent.probeEnvBtn"))}</button>
        <button id="btn-insp-smoke" type="button" class="btn btn-primary btn-xs" ${liveBrainWorker ? "" : "disabled"}>${esc(t("inspAgent.smokeTestBtn"))}</button>
        <button id="btn-insp-hub" type="button" class="btn btn-ghost btn-xs">${esc(t("inspAgent.openNodeHubBtn"))}</button>
      </div>
    </div>
    ${appState.nodeHub.activeDiag && appState.nodeHub.activeDiag.kind !== "provision_brain" ? renderDiagnosticResultCard(appState.nodeHub.activeDiag) : ""}
    <div class="action-row">
      ${
        placed._virtual
          ? `<button id="btn-place-project-canvas" class="btn btn-secondary btn-sm">${esc(t("inspAgent.placeOnCanvasBtn"))}</button>`
          : `<button id="btn-remove-canvas" class="btn btn-secondary btn-sm">${esc(t("inspAgent.removeFromCanvasBtn"))}</button>`
      }
      <button id="btn-delete-inv" class="btn btn-danger btn-sm">${esc(t("inspAgent.deleteGloballyBtn"))}</button>
    </div>
      </div>
    </details>
  `;
  bodyEl.innerHTML = `<div id="agent-inspector-content">${fullHtml}</div>`;
  const contentEl = document.getElementById("agent-inspector-content");
  if (!contentEl) return;
  if (contentEl.parentNode !== bodyEl) contentEl.innerHTML = fullHtml;

  const selRole = document.getElementById("sel-agent-role");
  if (selRole) {
    selRole.addEventListener("change", (e) => {
      agent.role = e.target.value;
      followPresetPrompt(agent, promptRole);
      scheduleSave();
      renderCanvas();
      renderInspector();
    });
  }
  contentEl.querySelectorAll("[data-brain-flag]").forEach((chk) => {
    chk.addEventListener("change", () => {
      updateLiveBrainConfig(chk.dataset.brainId, { [chk.dataset.brainFlag]: chk.checked });
    });
  });
  const inpManagedWorkdir = document.getElementById("inp-brain-managed-workdir");
  if (inpManagedWorkdir) {
    inpManagedWorkdir.addEventListener("input", (e) => {
      const bid = inpManagedWorkdir.dataset.brainManagedWorkdirId;
      if (bid) brainManagedUiState.draftWorkdirs.set(bid, e.target.value);
    });
  }
  const chkBrainManaged = document.getElementById("chk-brain-managed");
  if (chkBrainManaged) {
    chkBrainManaged.addEventListener("change", () => {
      const bid = chkBrainManaged.dataset.brainManagedId;
      const workdir = document.getElementById("inp-brain-managed-workdir")?.value ?? "";
      setLiveBrainManaged(bid, chkBrainManaged.checked, workdir);
    });
  }
  const btnRetryManaged = document.getElementById("btn-retry-brain-managed");
  if (btnRetryManaged) {
    btnRetryManaged.addEventListener("click", () => {
      const bid = btnRetryManaged.dataset.brainManagedRetry;
      const workdir = document.getElementById("inp-brain-managed-workdir")?.value ?? "";
      setLiveBrainManaged(bid, true, workdir);
    });
  }
  contentEl.querySelectorAll("[data-wake-brain]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const bid = btn.dataset.wakeBrain || "";
      if (bid && typeof wakeLiveBrain === "function") {
        await wakeLiveBrain(bid, { btn });
      }
    });
  });
  contentEl.querySelectorAll("[data-copy-brain-attach]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const cmd = btn.dataset.copyBrainAttach || "";
      if (cmd) copyTextWithToast(cmd, t("inspAgent.attachCmdLabel"));
    });
  });
  const selBrainScope = document.getElementById("sel-brain-scope");
  if (selBrainScope) {
    selBrainScope.addEventListener("change", (e) => {
      agent.brain_scope = e.target.value;
      scheduleSave();
    });
  }
  const inpBrainDir = document.getElementById("inp-brain-dir");
  if (inpBrainDir) {
    inpBrainDir.addEventListener("change", (e) => {
      agent.brain_dir = e.target.value.trim();
      scheduleSave();
    });
  }
  const btnActivateBrain = document.getElementById("btn-activate-brain");
  if (btnActivateBrain) {
    btnActivateBrain.addEventListener("click", async () => {
      await provisionAgentAsBrain(agent, brainAgentId);
    });
  }
  const btnOpenBrainChat = document.getElementById("btn-open-brain-chat");
  if (btnOpenBrainChat) {
    btnOpenBrainChat.addEventListener("click", () => {
      const liveBrain = liveBrainForAgent(agent);
      openBrainChat({
        brainId: liveBrain?.brain_id || agent.brain_id || agent.id,
        brainName: agent.name || agent.id,
        projectId: appState.live.projectId || getCanvasLiveProjectId(canvas),
      });
    });
  }

  document.getElementById("btn-agent-dispatch")?.addEventListener("click", () => {
    if (typeof openDispatchModal === "function") {
      openDispatchModal({ preselectedAgentId: brainAgentId });
    }
  });
  document.getElementById("btn-agent-open-session")?.addEventListener("click", (e) => {
    if (sessionTarget && typeof openSessionInTerminal === "function") openSessionInTerminal(sessionTarget, e.currentTarget);
  });
  document.getElementById("btn-revoke-brain")?.addEventListener("click", async () => {
    if (liveBrain?.brain_id) await revokeLiveBrain(liveBrain.brain_id, agent);
  });
  document.getElementById("btn-insp-ping")?.addEventListener("click", () => triggerNodeDiagnostic(brainNodeId, "ping", brainAgentId));
  document.getElementById("btn-insp-probe")?.addEventListener("click", () => triggerNodeDiagnostic(brainNodeId, "probe", brainAgentId));
  document.getElementById("btn-insp-smoke")?.addEventListener("click", () => triggerNodeDiagnostic(brainNodeId, "smoke_test", brainAgentId));
  document.getElementById("btn-insp-hub")?.addEventListener("click", () => openNodeHub("executors", { nodeId: brainNodeId, agentId: brainAgentId }));
  document.getElementById("inp-agent-concurrency")?.addEventListener("change", async (e) => {
    agent.max_concurrency = Math.max(1, Math.min(16, Number(e.target.value) || 1));
    e.target.value = String(agent.max_concurrency);
    scheduleSave();
    if (liveBrainWorker?.node_id) await syncModelToLiveWorker({ quiet: false });
  });

  document.getElementById("btn-probe-one").addEventListener("click", async () => {
    try {
      await saveNow();
      const res = await apiFetch(`/api/agents/${encodeURIComponent(agent.id)}/probe`, {
        method: "POST",
        body: JSON.stringify({ preserve_running: true }),
      });
      appState.data = res.state;
      renderAll({ forceInspector: true });
      showToast(t("inspAgent.probeResultToast", { state: res.probe.state, detail: res.probe.detail }), res.probe.state === "FAULT" ? "warn" : "success");
    } catch (err) {
      showToast(t("inspAgent.probeFailedToast", { message: err.message }), "error");
    }
  });

  bindTextInput("inp-name", (v) => (agent.name = v), { redraw: true });
  bindTextInput("inp-model-custom", (v) => {
    agent.provider = agent.provider || { type: "custom_cli" };
    agent.provider.model_hint = v.trim();
  }, { redraw: true });
  bindTextInput("inp-probe-target", (v) => {
    agent.connector.probe_target = v;
    agent.connector.endpoint = v;
  });
  bindTextInput("inp-cred", (v) => (agent.connector.credential_ref = v));
  bindTextInput("inp-summary-hint", (v) => (agent.summary_hint = v), { redraw: true });
  bindPromptSummary(agent);

  const drawModelSyncError = (message) => {
    if (message) modelSyncErrors.set(agent.id, message);
    else modelSyncErrors.delete(agent.id);
    const slot = appState.selection?.id === agent.id ? document.getElementById("model-sync-slot") : null;
    if (slot) slot.innerHTML = modelSyncErrorHtml(agent.id);
  };
  const syncModelToLiveWorker = async ({ quiet = false, accountLabel = null } = {}) => {
    if (!liveBrainWorker?.node_id) return;
    try {
      await refreshNodeHubData({ silent: true });
      const hostNode = (appState.nodeHub.nodes || []).find((n) => n.node_id === liveBrainWorker.node_id);
      const existingCfg =
        (hostNode?.configured_executors || []).find((e) => e.agent_id === liveBrainWorker.agent_id) || {};
      const effectiveBinary =
        existingCfg.binary ||
        liveBrainWorker.binary ||
        (liveBrainWorker.executor_type === "claude_code" ? "claude" : liveBrainWorker.executor_type);
      const effectiveExecutorType = existingCfg.executor_type || liveBrainWorker.executor_type;
      const reportedModels = (hostNode?.executors || []).find(
        (e) => e.agent_id === liveBrainWorker.agent_id
      )?.available_models ?? liveBrainWorker.available_models;
      const rawModelHint = (agent.provider?.model_hint ?? liveBrainWorker.model_hint ?? "").trim();
      const safeModelHint =
        !reportedModels?.length && typeof sanitizeModelHint === "function"
          ? sanitizeModelHint(rawModelHint, {
              binary: effectiveBinary,
              executorType: effectiveExecutorType,
              providerType: agent.provider?.type,
            })
          : rawModelHint;
      if (agent.provider && rawModelHint && !safeModelHint) {
        agent.provider.model_hint = "";
      }
      const payload = {
        ...existingCfg,
        agent_id: liveBrainWorker.agent_id,
        executor_type: effectiveExecutorType,
        adapter_mode: existingCfg.adapter_mode || liveBrainWorker.adapter_mode || "cli_exec",
        binary: effectiveBinary,
        max_concurrency: Math.max(1, Math.min(16, Number(agent.max_concurrency) || existingCfg.max_concurrency || liveBrainWorker.max_concurrency || 1)),
        model_hint: safeModelHint,
        reasoning_effort: (agent.provider?.reasoning_effort || "").trim(),
        enabled: true,
      };
      // B76: the label lives in the Broker's executor configuration, not on the canvas card. Sent only when the
      // operator changed it, so other saves leave it as stored.
      if (accountLabel !== null) payload.account_label = accountLabel;
      await apiFetch(`/api/live/nodes/${encodeURIComponent(liveBrainWorker.node_id)}/executors`, {
        method: "POST",
        body: JSON.stringify(payload),
      });
      await saveNow();
      if (!quiet) {
        const acpLevels = providerType === "acp" ? acpEffortLevels(liveBrainWorker, payload.model_hint) : null;
        const effortPending = providerType === "acp" && !acpLevels && payload.reasoning_effort;
        showToast(
          t("inspAgent.hotSyncModelToast", {
            agent: liveBrainWorker.agent_id,
            model: payload.model_hint || t("inspAgent.defaultVal"),
            effort: effortPending ? t("inspAgent.effortPending", { effort: payload.reasoning_effort })
              : effectiveEffort(providerType, payload.reasoning_effort, acpLevels) || t("inspAgent.defaultVal"),
          }),
          "success"
        );
      }
      drawModelSyncError("");
      return true;
    } catch (err) {
      drawModelSyncError(err.message);
      showToast(t("inspAgent.hotSyncModelFailed", { message: err.message }), "error");
      return false;
    }
  };

  document.getElementById("inp-agent-account-label")?.addEventListener("change", async (e) => {
    const label = e.target.value.trim();
    if (!/^[\p{L}\p{N}_ .-]{0,64}$/u.test(label)) {
      showToast(t("inspAgent.accountLabelInvalid"), "warn");
      return;
    }
    e.target.value = label;
    if (!(await syncModelToLiveWorker({ quiet: true, accountLabel: label }))) return;
    showToast(t(label ? "inspAgent.accountLabelSaved" : "inspAgent.accountLabelCleared", { agent: liveBrainWorker.agent_id, label }), "success");
  });

  document.getElementById("btn-refresh-models")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    btn.textContent = t("inspAgent.refreshModelsBusy");
    try {
      const models = await apiFetch(`/api/live/agents/${encodeURIComponent(liveBrainWorker.agent_id)}/refresh-models`, {
        method: "POST",
      });
      // The Worker re-registered with the new list; apply it here so the dropdown shows it without waiting.
      for (const w of appState.live.workers || []) {
        if (w.agent_id !== liveBrainWorker.agent_id || w.node_id !== liveBrainWorker.node_id) continue;
        w.available_models = Array.isArray(models.available_models) ? models.available_models : [];
        w.default_model = models.default_model || "";
        w.models_detail = models.models_detail || "";
        if (Array.isArray(models.effort_levels)) w.effort_levels = models.effort_levels;
      }
      showToast(
        models.models_detail
          ? t("inspAgent.modelsProbeFailed", { reason: models.models_detail })
          : t("inspAgent.refreshModelsDone", { count: (models.available_models || []).length }),
        models.models_detail ? "warn" : "success"
      );
    } catch (err) {
      showToast(t("inspAgent.refreshModelsFailed", { message: err.message }), "error");
    }
    renderInspector();
  });

  function clearInvalidOption(select, errorId) {
    if (!select.getAttribute?.("aria-invalid")) return;
    document.getElementById(errorId)?.classList.add("hidden");
    select.removeAttribute("aria-invalid");
    select.removeAttribute("aria-describedby");
    select.style.removeProperty("color");
    select.querySelector("option:disabled")?.remove();
  }

  const sendModel = async () => {
    if (!(await syncModelToLiveWorker({ quiet: false })) || providerType !== "acp") return;
    renderInspector();
    showAcpEffortsWhenRead(liveBrainWorker.agent_id, liveBrainWorker.node_id, (agent.provider?.model_hint || "").trim());
  };
  document.getElementById("sel-model-hint")?.addEventListener("change", async (e) => {
    const val = e.target.value;
    const customInp = document.getElementById("inp-model-custom");
    if (val === "__custom__" && customInp) {
      customInp.classList.remove("hidden");
      customInp.focus();
      return;
    }
    customInp?.classList.add("hidden");
    clearInvalidOption(e.target, "model-hint-error");
    agent.provider = agent.provider || { type: "custom_cli" };
    agent.provider.model_hint = val;
    scheduleSave();
    renderCanvas();
    if (liveBrainWorker?.node_id) await sendModel();
  });
  document.getElementById("inp-model-custom")?.addEventListener("change", async () => {
    if (liveBrainWorker?.node_id) await sendModel();
  });
  document.getElementById("inp-reasoning-effort")?.addEventListener("change", async (e) => {
    agent.provider = agent.provider || { type: "custom_cli" };
    clearInvalidOption(e.target, "effort-error");
    agent.provider.reasoning_effort = e.target.value;
    scheduleSave();
    renderCanvas();
    if (liveBrainWorker?.node_id) {
      await syncModelToLiveWorker({ quiet: false });
    }
  });
  document.getElementById("model-sync-slot")?.addEventListener("click", (e) => {
    if (e.target.closest?.("#btn-retry-model-sync")) syncModelToLiveWorker({ quiet: false });
  });

  document.getElementById("inp-depth").addEventListener("change", (e) => {
    agent.visibility_depth = e.target.value;
    scheduleSave();
  });
  document.getElementById("inp-provider").addEventListener("change", (e) => {
    agent.provider.type = e.target.value;
    followPresetPrompt(agent, promptRole);
    scheduleSave();
    renderCanvas();
    renderInspector();
  });
  document.getElementById("inp-connector").addEventListener("change", (e) => {
    agent.connector.type = e.target.value;
    scheduleSave();
    renderCanvas();
  });

  document.getElementById("btn-sync-single")?.addEventListener("click", () => openSyncModal([agent.id]));
  document.getElementById("btn-remove-canvas")?.addEventListener("click", () => removeCardFromCanvas(agent.id, canvas));
  document.getElementById("btn-place-project-canvas")?.addEventListener("click", () => {
    placeCardOnCanvas(canvas, agent.id, "agent");
    scheduleSave();
    renderAll({ forceInspector: true });
    showToast(t("inspAgent.placedOnCanvasToast", { name: agent.name, canvas: canvas.name }), "success");
  });
  document.getElementById("btn-delete-inv").addEventListener("click", () => deleteEntityGlobally(agent.id, "agents"));
}
