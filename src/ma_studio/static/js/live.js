/* Topology Studio · Broker snapshot mapping, status labels, SSE. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Live Broker Mapping & SSE Sync ---------------- */

function getCanvasAgentsOnActive() {
  const canvas = getActiveCanvas();
  const invMap = getAllInventoryMap();
  if (!canvas) return [];
  return canvas.cards.filter((card) => card.kind === "agent").map((card) => invMap.get(card.entity_id)).filter(Boolean);
}

/* The canvas card that is this Broker agent: the card whose ID is the agent ID (the Node Hub creates and renames
 * cards with that ID, and edge permissions are published by it). An agent without a card maps to no card (B122):
 * guessing one by product type or position showed another executor's live state on an unconnected card. */
function mapAgentIdToCanvasAgentId(agentId, canvasAgents) {
  if (!agentId) return null;
  return canvasAgents.some((a) => a.id === agentId) ? agentId : null;
}

function findLiveExecutorForAgent(agent) {
  if (!agent?.id) return null;
  const fromWorkers = (appState.live.workers || []).find((w) => w.agent_id === agent.id);
  if (fromWorkers) return fromWorkers;
  for (const node of appState.nodeHub.nodes || []) {
    const ex = (node.executors || []).find((e) => e.agent_id === agent.id);
    if (ex) return ex;
    const cfg = (node.configured_executors || []).find((e) => e.agent_id === agent.id);
    if (cfg) return cfg;
  }
  return null;
}

function resolveAgentProviderType(agent, liveWorker = null) {
  const configured = agent?.provider?.type;
  if (configured && configured !== "custom_cli" && configured !== "custom") return configured;
  const worker = liveWorker || findLiveExecutorForAgent(agent);
  if (worker?.executor_type && worker.executor_type !== "custom") {
    return worker.executor_type;
  }
  return configured || worker?.executor_type || "custom_cli";
}

function getAgentStatusDotTitle(agent, effStatus = null) {
  const eff = effStatus || getEffectiveAgentStatus(agent);
  const st = eff?.state || "UNKNOWN";
  if (st === "IDLE") return t("live.dotReady");
  if (st === "RUNNING") {
    return t("live.dotRunning", { detail: eff.current_task ? t("live.parenDetail", { detail: eff.current_task }) : "" });
  }
  if (st === "FAULT") {
    return t("live.dotFault", { detail: eff.error_detail ? t("live.parenDetail", { detail: eff.error_detail }) : "" });
  }
  if (st === "OFFLINE") {
    return t("live.dotOffline", { detail: eff.error_detail ? t("live.parenDetail", { detail: eff.error_detail }) : "" });
  }
  return t("live.dotUnknown", { detail: eff.error_detail ? t("live.parenDetail", { detail: eff.error_detail }) : "" });
}

const _brainWakeInFlight = new Set();

function _resolveBrainDisplayName(brainId, agent = null, ctx = {}) {
  const explicit = String(ctx?.name || agent?.name || "").trim();
  if (explicit) return explicit;
  const bid = String(brainId || "").trim();
  if (!bid) return "";
  const agents = typeof appState !== "undefined" ? appState?.data?.inventory?.agents : null;
  if (Array.isArray(agents)) {
    const match = agents.find((a) => a && (a.brain_id === bid || a.id === bid));
    if (match?.name && String(match.name).trim()) return String(match.name).trim();
  }
  return bid;
}

/**
 * Plain-language stalled status line shared by the inbox (`brain_stalled`) and Brain agent card (`stalled: true`).
 * reason "idle"  -> Brain {name} 停下了：{minutes} 分钟没有处理事件
 * reason "quota" -> Brain {name} 额度用完，约 {time} 恢复
 */
function formatBrainStalledStatus(source, ctx = {}) {
  const src = source && typeof source === "object" ? source : {};
  const brainId = String(src.brain_id || ctx?.brainId || "").trim();
  const name = _resolveBrainDisplayName(brainId, ctx?.agent || null, ctx);
  const nowDate = ctx?.now instanceof Date ? ctx.now : ctx?.now != null ? new Date(ctx.now) : new Date();
  const nowMs = nowDate.getTime();

  const inboxItems = typeof appState !== "undefined" ? appState?.live?.inbox?.items : null;
  const inboxItem =
    !src.reason && brainId && Array.isArray(inboxItems)
      ? inboxItems.find((it) => it && it.kind === "brain_stalled" && String(it.brain_id || "").trim() === brainId) || null
      : null;

  const reason = String(src.reason || inboxItem?.reason || "idle").trim().toLowerCase();
  if (reason === "quota") {
    const resumeAt = src.resume_at || inboxItem?.resume_at || null;
    const localTime = resumeAt && typeof formatWaitingLocalTime === "function"
      ? formatWaitingLocalTime(resumeAt, nowDate)
      : "";
    if (name && localTime) return t("brainStalled.quota", { name, time: localTime });
    if (name) return t("brainStalled.quotaNoTime", { name });
    if (localTime) return t("brainStalled.quotaUnnamed", { time: localTime });
    return t("brainStalled.quotaFallback");
  }

  const refIso = src.last_await_at || inboxItem?.last_await_at || src.stalled_since || src.sort_at || null;
  let minutes = null;
  if (refIso && Number.isFinite(nowMs)) {
    const refMs = Date.parse(refIso);
    if (Number.isFinite(refMs) && nowMs >= refMs) {
      minutes = Math.floor((nowMs - refMs) / 60000);
    }
  }
  if (name && minutes !== null) return t("brainStalled.idle", { name, minutes });
  if (name) return t("brainStalled.idleNoMins", { name });
  if (minutes !== null) return t("brainStalled.idleUnnamed", { minutes });
  return t("brainStalled.idleFallback");
}

async function wakeLiveBrain(brainId, { btn = null, path = "" } = {}) {
  const bid = String(brainId || "").trim();
  const url = String(path || "").trim() || (bid ? `/api/live/brains/${encodeURIComponent(bid)}/wake` : "");
  if (!url) return null;
  if (bid && _brainWakeInFlight.has(bid)) return null;
  if (bid) _brainWakeInFlight.add(bid);
  if (btn) btn.disabled = true;
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: studioHeaders({ "Content-Type": "application/json" }),
    });
    let payload = null;
    try {
      payload = await res.json();
    } catch {
      payload = null;
    }
    if (!res.ok) {
      const msg =
        (payload && typeof payload.detail === "string" && payload.detail) ||
        (payload && typeof payload.message === "string" && payload.message) ||
        (payload && typeof payload.error === "string" && payload.error) ||
        `HTTP ${res.status}`;
      if (typeof showToast === "function") {
        showToast(msg, res.status === 409 ? "warn" : "error");
      }
      return null;
    }
    if (typeof showToast === "function") {
      showToast(t("live.brainWakeRequestedToast", { id: bid || "Brain" }), "success");
    }
    if (typeof refreshLiveSnapshot === "function") {
      await refreshLiveSnapshot({ silent: true });
    }
    if (typeof renderInspector === "function") {
      renderInspector();
    }
    return payload ?? { ok: true };
  } catch (err) {
    if (typeof showToast === "function") {
      showToast(err?.message || t("live.brainWakeFailedToast", { message: String(err || "") }), "error");
    }
    return null;
  } finally {
    if (bid) _brainWakeInFlight.delete(bid);
    if (btn) btn.disabled = false;
  }
}

function getBrainDriverInfo(brain, fallback = null, ctx = {}) {
  if (!appState.live.connected) {
    return {
      state: "UNKNOWN",
      label: t("live.brainStateUnknown"),
      pillClass: "pill-brain-disconnected",
      detail: "",
      showDetail: false,
      isDisconnected: true,
      title: t("live.brainUnknownTitle"),
    };
  }
  if (brain) {
    if (brain.revoked_at) {
      return {
        state: "REVOKED",
        label: t("live.brainRevoked"),
        pillClass: "pill-brain-disconnected",
        detail: "",
        showDetail: false,
        isDisconnected: true,
        title: t("live.brainRevokedTitle", { id: brain.brain_id }),
      };
    }
    if (brain.stalled) {
      const stalledLine = formatBrainStalledStatus(brain, ctx);
      return {
        state: "STALLED",
        label: t("live.brainStalled"),
        pillClass: "pill-brain-warn",
        detail: stalledLine,
        showDetail: true,
        isDisconnected: false,
        title: stalledLine,
      };
    }
    const ds = brain.driver_state || "";
    const detail = String(brain.driver_detail || "").trim();
    if (ds === "RUNNING") {
      return {
        state: "RUNNING",
        label: t("live.brainRunning"),
        pillClass: "pill-brain-ready",
        detail,
        showDetail: false,
        isDisconnected: false,
        title: detail ? t("live.brainRunningTitleDetail", { detail }) : t("live.brainRunningTitle"),
      };
    }
    // F35: Brains on CLIs without a background mode (Codex, AGY) are woken per event, one turn at a time.
    if (ds === "TURN_RUNNING") {
      return {
        state: "TURN_RUNNING",
        label: t("live.brainTurnRunning"),
        pillClass: "pill-brain-ready",
        detail,
        showDetail: true,
        isDisconnected: false,
        title: detail ? t("live.brainTurnRunningTitleDetail", { detail }) : t("live.brainTurnRunningTitle"),
      };
    }
    if (ds === "IDLE") {
      return {
        state: "IDLE",
        label: t("live.brainIdle"),
        pillClass: "pill-brain-ready",
        detail,
        showDetail: false,
        isDisconnected: false,
        title: detail ? t("live.brainTurnRunningTitleDetail", { detail }) : t("live.brainIdleTitle"),
      };
    }
    if (ds === "INTERACTIVE") {
      return {
        state: "INTERACTIVE",
        label: t("live.brainInteractive"),
        pillClass: "pill-brain",
        detail,
        showDetail: false,
        isDisconnected: false,
        title: detail ? t("live.brainInteractiveTitleDetail", { detail }) : t("live.brainInteractiveTitle"),
      };
    }
    if (ds === "CIRCUIT_OPEN") {
      return {
        state: "CIRCUIT_OPEN",
        label: t("live.brainCircuitOpen"),
        pillClass: "pill-brain-error",
        detail,
        showDetail: true,
        isDisconnected: true,
        title: detail ? t("live.brainCircuitOpenTitleDetail", { detail }) : t("live.brainCircuitOpenTitle"),
      };
    }
    if (ds === "FAILED" && brain.quota_resume_at) {
      // The Broker starts the next turn by itself at this time.
      const line = t("live.brainQuotaWaitLine", { time: formatWaitingLocalTime(brain.quota_resume_at) });
      return {
        state: "QUOTA_WAIT",
        label: t("live.brainQuotaWait"),
        pillClass: "pill-brain-warn",
        detail: line,
        showDetail: true,
        isDisconnected: false,
        title: detail || line,
      };
    }
    if (ds === "FAILED" && brain.driver_mode === "turns") {
      return {
        state: "FAILED",
        label: t("live.brainTurnFailed"),
        pillClass: "pill-brain-warn",
        detail,
        showDetail: true,
        isDisconnected: false,
        title: detail ? t("live.brainTurnFailedTitleDetail", { detail }) : t("live.brainTurnFailedTitle"),
      };
    }
    if (ds === "STARTING") {
      return {
        state: "STARTING",
        label: t("live.brainStarting"),
        pillClass: "pill-brain",
        detail,
        showDetail: false,
        isDisconnected: false,
        title: detail ? t("live.brainStartingTitleDetail", { detail }) : t("live.brainStarting"),
      };
    }
    if (ds === "STOPPING") {
      return {
        state: "STOPPING",
        label: t("live.brainStopping"),
        pillClass: "pill-brain-disconnected",
        detail,
        showDetail: false,
        isDisconnected: false,
        title: detail ? t("live.brainStoppingTitleDetail", { detail }) : t("live.brainStopping"),
      };
    }
    if (ds === "INTERACTIVE_CONFLICT") {
      return {
        state: "INTERACTIVE_CONFLICT",
        label: t("live.brainConflict"),
        pillClass: "pill-brain-warn",
        detail,
        showDetail: true,
        isDisconnected: false,
        title: detail ? t("live.brainConflictTitleDetail", { detail }) : t("live.brainConflict"),
      };
    }
    if (ds === "NEEDS_TRUST") {
      return {
        state: "NEEDS_TRUST",
        label: t("live.brainNeedsTrust"),
        pillClass: "pill-brain-warn",
        detail,
        showDetail: true,
        isDisconnected: true,
        title: detail ? t("live.brainNeedsTrustTitleDetail", { detail }) : t("live.brainNeedsTrust"),
      };
    }
    if (ds === "FAILED") {
      return {
        state: "FAILED",
        label: t("live.brainFailed"),
        pillClass: "pill-brain-error",
        detail,
        showDetail: true,
        isDisconnected: true,
        title: detail ? t("live.brainFailedTitleDetail", { detail }) : t("live.brainFailed"),
      };
    }
    if (brain.online) {
      return {
        state: "USER_ATTACHED",
        label: t("live.brainInteractive"),
        pillClass: "pill-brain",
        detail: "",
        showDetail: false,
        isDisconnected: false,
        title: t("live.brainUserAttachedTitle", { id: brain.brain_id }),
      };
    }
    if (ds === "STOPPED") {
      return {
        state: "STOPPED",
        label: t("live.brainStopped"),
        pillClass: "pill-brain-disconnected",
        detail,
        showDetail: false,
        isDisconnected: true,
        title: detail ? t("live.brainStoppedTitleDetail", { detail }) : t("live.brainStoppedTitle"),
      };
    }
    return {
      state: "UNMANAGED",
      label: t("live.brainUnmanaged"),
      pillClass: "pill-brain-disconnected",
      detail: "",
      showDetail: false,
      isDisconnected: true,
      title: t("live.brainUnmanagedIdTitle", { id: brain.brain_id }),
    };
  }
  if (fallback?.recent) {
    return {
      state: "USER_ATTACHED",
      label: t("live.brainInteractive"),
      pillClass: "pill-brain",
      detail: "",
      showDetail: false,
      isDisconnected: false,
      title: t("live.brainRecentTitle"),
    };
  }
  return {
    state: "UNMANAGED",
    label: t("live.brainUnmanaged"),
    pillClass: "pill-brain-disconnected",
    detail: "",
    showDetail: false,
    isDisconnected: true,
    title: t("live.brainUnmanagedTitle"),
  };
}

function renderBrainSessionPill(agent, roleInfo = null) {
  const info = roleInfo || getCanvasAgentRoleInfo(agent);
  const isBrain = agent?.role === "brain" || info.isBrain;
  if (!isBrain) return "";
  if (!appState.live.connected) {
    return `<span class="pill pill-brain-disconnected" title="${esc(t("live.pillDisconnectedTitle"))}">${esc(t("live.pillDisconnectedLabel"))}</span>`;
  }
  const liveBrain = liveBrainForAgent(agent);
  if (liveBrain) {
    const driver = getBrainDriverInfo(liveBrain, null, { agent });
    return `<span class="pill ${esc(driver.pillClass)}" title="${esc(driver.title)}">🧠 ${esc(driver.label)}</span>`;
  }
  const bs = appState.live.brainStatus;
  if (bs && bs.known !== false) {
    if (bs.waiting > 0 || bs.connected) {
      const title = bs.last_seen_at
        ? t("live.pillAttachedSeenTitle", { time: bs.last_seen_at })
        : t("live.pillAttachedTitle");
      return `<span class="pill pill-brain" title="${esc(title)}">${esc(t("live.pillAttachedLabel"))}</span>`;
    }
    return info.brainReady
      ? `<span class="pill pill-brain-disconnected" title="${esc(t("live.pillUnmanagedMcpTitle"))}">${esc(t("live.pillUnmanagedLabel"))}</span>`
      : `<span class="pill pill-brain" title="${esc(t("live.pillInactiveBrainTitle"))}">🧠 Brain</span>`;
  }
  return `<span class="pill ${info.brainReady ? "pill-brain" : "pill-brain-disconnected"}" title="${esc(t("live.pillUnknownBrainTitle"))}">${esc(info.brainReady ? t("live.pillBrainReadyLabel") : "🧠 Brain")}</span>`;
}

function getEffectiveAgentStatus(agent) {
  if (!agent) return { state: "UNKNOWN", current_task: null, error_detail: null };
  if (!appState.live.connected) {
    return { state: "UNKNOWN", current_task: null, error_detail: appState.live.reason || t("live.brokerNotConnected") };
  }

  const canvasAgents = getCanvasAgentsOnActive();
  const matchingWorkers = (appState.live.workers || []).filter(
    (w) => mapAgentIdToCanvasAgentId(w.agent_id, canvasAgents) === agent.id
  );
  const runningTask = (appState.live.mappedRuns || [])
    .flatMap((r) => r.tasks || [])
    .find((tk) => tk.assignee_agent_id === agent.id && tk.status === "RUNNING");

  if (runningTask || matchingWorkers.some((w) => w.health === "BUSY")) {
    return {
      state: "RUNNING",
      current_task: runningTask ? `${runningTask.code}: ${runningTask.title}` : t("agentState.RUNNING"),
      error_detail: null,
    };
  }
  if (matchingWorkers.some((w) => w.health === "READY")) {
    return { state: "IDLE", current_task: null, error_detail: null };
  }
  if (matchingWorkers.length > 0) {
    const w = matchingWorkers[0];
    const state = w.health === "OFFLINE" ? "OFFLINE" : "FAULT";
    return { state, current_task: null, error_detail: w.health_detail || `${w.agent_id}: ${healthText(w.health)}` };
  }
  return { state: "OFFLINE", current_task: null, error_detail: t("live.noMatchingAgent") };
}

function normalizeLiveTaskStatus(rawStatus) {
  if (rawStatus === "AWAITING_APPROVAL") return rawStatus;
  if (rawStatus === "PENDING_DEPS" || rawStatus === "BLOCKED_DEPS") return "BLOCKED_DEPS";
  if (rawStatus === "QUEUED") return "QUEUED";
  if (rawStatus === "LEASED" || rawStatus === "RUNNING") return "RUNNING";
  if (LIVE_REVIEW_STATUSES.includes(rawStatus)) return rawStatus;
  // B22: the merge result is being verified; integration moves only if it passes. Not a failure (P1).
  if (rawStatus === "MERGE_VERIFYING" || rawStatus === "MERGE_CONFLICT") return rawStatus;
  if (rawStatus === "ACCEPTED") return "ACCEPTED";
  if (rawStatus === "DROPPED" || rawStatus === "CANCELLED") return "DROPPED";
  return "FAILED";
}

function normalizeBrokerRuns(snapshot) {
  if (!snapshot || !Array.isArray(snapshot.runs)) return [];
  const canvas = getActiveCanvas();
  const invMap = getAllInventoryMap();
  const canvasAgents = getCanvasAgentsOnActive();
  // The project card bound to this snapshot's project (not simply the first project card on the canvas).
  const projectId = snapshot.project_id || appState.live.projectId;
  const primaryProjectEntityId = (canvas?.cards || [])
    .filter((card) => card.kind === "project")
    .map((card) => invMap.get(card.entity_id))
    .find((d) => d && d.project_id && d.project_id === projectId)?.id || null;

  return snapshot.runs.map((run, idx) => {
    const color = LIVE_RUN_COLORS[idx % LIVE_RUN_COLORS.length];
    const tasks = (run.tasks || []).map((t) => {
      const assigneeId = mapAgentIdToCanvasAgentId(t.target_agent, canvasAgents);
      const assigneeAgent = invMap.get(assigneeId);
      const rawStatus = t.status || "QUEUED";
      const uiStatus = normalizeLiveTaskStatus(rawStatus);
      const summary = t.verification?.summary || t.objective_summary || "";
      return {
        id: t.task_id,
        code: t.task_id,
        title: t.title,
        task_type: t.task_type,
        status: uiStatus,
        raw_status: rawStatus,
        needs_operator: Boolean(t.needs_operator),
        escalation_reasons: t.escalation_reasons || [],
        target_agent: t.target_agent,
        dispatcher_agent_id: null,
        assignee_agent_id: assigneeId,
        directory_id: primaryProjectEntityId,
        env_id: assigneeAgent?.connector?.host_env_id || null,
        depends_on: t.depends_on || [],
        worktree_branch: t.worktree_branch || null,
        head_commit: t.head_commit || null,
        explore: t.explore === true,
        reasoning_effort: t.reasoning_effort || "",
        branch_deleted: t.branch_deleted === true,
        base_from_task: t.base_from_task || null,
        attempt_no: t.attempt_no || 1,
        max_retries: t.max_retries || 3,
        elapsed_sec: 0,
        stage: t.stage || null,
        stage_label: t.stage || statusText(rawStatus),
        created_at: t.created_at || null,
        updated_at: t.updated_at || null,
        report_status: t.verification?.report_status || null,
        waiting: t.waiting || null,
        progress: t.progress || null,
        summary,
        verification: t.verification?.results || [],
        hygiene: t.verification?.hygiene || null,
        routing_rationale: t.routing_rationale || "",
        usage: t.usage || {},
        archived_at: t.archived_at || null,
        _live: true,
      };
    });
    return {
      id: run.run_id,
      code: run.run_id,
      title: run.title,
      goal: run.goal,
      status: run.status === "COMPLETED" ? "COMPLETED" : run.status === "ABORTED" ? "ABORTED" : "ACTIVE",
      raw_status: run.status,
      autonomy: run.autonomy || "semi",
      paused_reason: run.paused_reason || "",
      consecutive_failures: run.consecutive_failures || 0,
      total_attempts: run.total_attempts || 0,
      attempt_budget_used: run.attempt_budget_used ?? run.total_attempts ?? 0,
      usage: run.usage || {},
      brain_usage: run.brain_usage || {},
      started_at: run.started_at || null,
      deadline_at: run.deadline_at || null,
      finished_at: run.finished_at || null,
      archived_at: run.archived_at || null,
      owner_brain_id: run.owner_brain_id || null,
      canvas_id: run.canvas_id || null, // F61: the canvas the run was started on
      closing_check: run.closing_check || null,
      last_seen_at: typeof run.last_seen_at === "number" ? run.last_seen_at : null,
      color,
      tasks,
      _live: true,
    };
  });
}

function formatBrainLastSeen(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  const hhmm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const now = new Date();
  const isToday =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (isToday) return hhmm;
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hhmm}`;
}

function formatWaitingLocalTime(isoStr, now = new Date()) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  const hhmm = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const ref = now instanceof Date ? now : new Date(now);
  const isToday =
    d.getFullYear() === ref.getFullYear() &&
    d.getMonth() === ref.getMonth() &&
    d.getDate() === ref.getDate();
  if (isToday) return hhmm;
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hhmm}`;
}

function formatTaskWaitingText(task, waitingOverride = undefined, now = new Date()) {
  const rawStatus = task?.raw_status || task?.status || "";
  if (rawStatus !== "QUEUED" && rawStatus !== "BLOCKED_DEPS" && rawStatus !== "PENDING_DEPS") {
    return "";
  }
  const waiting = waitingOverride !== undefined ? waitingOverride : task?.waiting;
  if (!waiting || typeof waiting !== "object") return "";
  const reason = waiting.reason;
  const agent = waiting.agent_id || task?.target_agent || t("live.waitingExecutorFallback");
  if (reason === "quota") {
    const localTime = formatWaitingLocalTime(waiting.resets_at || waiting.not_before, now);
    return localTime ? t("live.waitingQuotaTime", { agent, time: localTime }) : t("live.waitingQuota", { agent });
  }
  if (reason === "backoff") {
    const localTime = formatWaitingLocalTime(waiting.not_before, now);
    return localTime ? t("live.waitingBackoffTime", { time: localTime }) : t("live.waitingBackoff");
  }
  if (reason === "dependencies") {
    const deps = Array.isArray(waiting.waiting_on) ? waiting.waiting_on.filter(Boolean) : [];
    if (!deps.length) return "";
    const sep = t("common.listSep");
    const label = deps.length <= 3 ? deps.join(sep) : t("ts.queue.depsMany", { shown: deps.slice(0, 2).join(sep), count: deps.length });
    return t("ts.queue.deps", { label });
  }
  if (reason === "scope_overlap" && waiting.other_task_id) {
    return t("ts.queue.scopeOverlap", { taskId: waiting.other_task_id });
  }
  if (reason === "worker_upgrade_required") return t("ts.queue.workerUpgradeRequired");
  if (reason === "agent_busy") {
    return t("ts.queue.agentBusy", { agent });
  }
  if (reason === "agent_offline") {
    return t("ts.queue.agentOffline", { agent });
  }
  return "";
}

function waitingCalloutHtml(waitingText) {
  if (!waitingText) return "";
  return `<div class="waiting-callout">⏳ ${esc(waitingText)}</div>`;
}

async function refreshLiveBrainStatus() {
  try {
    const data = await apiFetch("/api/live/brain-status");
    appState.live.brainStatus = {
      known: true,
      connected: Boolean(data?.connected),
      last_seen_at: data?.last_seen_at || null,
      waiting: Number(data?.waiting) || 0,
    };
    return appState.live.brainStatus;
  } catch (_err) {
    appState.live.brainStatus = {
      known: false,
      connected: false,
      last_seen_at: null,
      waiting: 0,
    };
    return null;
  }
}

async function refreshLiveSnapshot({ silent = false } = {}) {
  const canvas = getActiveCanvas();
  const resolveProjectId = (activeCanvas) =>
    (typeof getRunModeProjectId === "function" ? getRunModeProjectId() : null) ||
    getCanvasLiveProjectId(activeCanvas);
  const projectId = resolveProjectId(canvas);
  const includeArchived = appState.live.includeArchived;
  const isCurrent = () => {
    const active = getActiveCanvas();
    return active?.id === canvas?.id && resolveProjectId(active) === projectId
      && appState.live.includeArchived === includeArchived;
  };
  try {
    const q = new URLSearchParams();
    if (canvas?.id) q.set("canvas_id", canvas.id);
    if (projectId) q.set("project_id", projectId);
    if (includeArchived) q.set("include_archived", "1");
    const data = await apiFetch(`/api/live/snapshot?${q.toString()}`);
    let brains = [];
    try {
      brains = (await apiFetch("/api/live/brains")).brains || [];
    } catch {}
    if (!isCurrent()) return null;
    const projectChanged = appState.live.projectId !== data.project_id;
    appState.live.brains = brains;
    appState.live.connected = Boolean(data.connected);
    appState.live.brokerUrl = data.broker_url || null;
    appState.live.tailscale = data.tailscale || null;
    appState.live.reason = data.reason || "";
    appState.live.projectId = data.project_id || null;
    appState.live.projectRegistered = Boolean(data.project_registered);
    appState.live.projects = data.projects || [];
    appState.live.projectIndex = data.project_index || [];
    appState.live.workerNodes = data.worker_nodes || [];
    appState.live.envLocks = data.env_locks || {};
    appState.live.workers = data.workers || [];
    appState.live.snapshot = data.snapshot || null;
    appState.live.mappedRuns = normalizeBrokerRuns(data.snapshot);
    if (projectChanged) {
      appState.focusedRunId = null;
      appState.live.selectedTaskDetail = null;
      if (appState.live.eventSource) connectLiveSse();
    }
    await Promise.all([
      refreshLiveBrainStatus(),
      refreshNodeHubData({ silent: true }),
      refreshProjectMergeChecks(canvas),
      typeof refreshLiveInbox === "function"
        ? refreshLiveInbox(appState.live.projectRegistered ? appState.live.projectId : null)
        : Promise.resolve(),
    ]);
    if (appState.live.connected && !appState.live.eventSource) connectLiveSse();
    if (typeof updateBrainChatPresenceUi === "function" && typeof brainChatState !== "undefined" && brainChatState.open) {
      updateBrainChatPresenceUi();
    }
    const canvasChanged = await refreshCanvasIfIdle(data.canvas_revision);
    renderAll({ forceInspector: canvasChanged });
    return data;
  } catch (err) {
    if (!isCurrent()) return null;
    appState.live.connected = false;
    appState.live.tailscale = null;
    appState.live.reason = err.message;
    appState.live.projectIndex = [];
    appState.live.envLocks = {};
    appState.live.mergeChecksRefresh++;
    appState.live.mergeChecks.clear();
    if (appState.live.inbox) {
      appState.live.inbox = { projectId: null, items: [], total: 0, loaded: false, error: null };
    }
    disconnectLiveSse();
    await Promise.all([refreshLiveBrainStatus(), refreshNodeHubData({ silent: true })]);
    renderAll();
    if (!silent) showToast(t("live.brokerDisconnectedToast", { message: err.message }), "error");
    return null;
  }
}

async function refreshProjectMergeChecks(canvas) {
  const refresh = ++appState.live.mergeChecksRefresh;
  const projects = appState.live.connected ? [...getCanvasProjects(canvas).keys()] : [];
  const results = await Promise.allSettled(projects.map((id) =>
    apiFetch(`/api/live/projects/${encodeURIComponent(id)}/merge-checks`, { cache: "no-store" })
  ));
  if (refresh !== appState.live.mergeChecksRefresh || getActiveCanvas()?.id !== canvas?.id) return;
  appState.live.mergeChecks = new Map(projects.map((id, i) => [
    id, results[i].status === "fulfilled" ? results[i].value : null,
  ]));
}

function projectMergeChecks(projectId) {
  return appState.live.connected ? appState.live.mergeChecks.get(projectId) : null;
}

function mergeCheckStatus(check) {
  if (!check) return t("common.unknown");
  return check.status === "RUNNING" ? t("live.mergeCheckRunning") : t("live.mergeCheckQueued");
}

function liveBrainForAgent(agent) {
  if (!agent) return null;
  const brains = appState.live.brains || [];
  if (agent.brain_id) {
    const byBrainId = brains.find((b) => b.brain_id === agent.brain_id);
    if (byBrainId) return byBrainId;
  }
  if (agent.id) {
    return brains.find((b) => b.brain_id === agent.id) || null;
  }
  return null;
}

function brainPresenceLabel(brain) {
  if (!brain) return "";
  if (brain.revoked_at) return t("live.brainRevoked");
  if (brain.online) return t("nodeStatus.ONLINE");
  if (!brain.last_seen_at) return t("live.brainNeverConnected");
  const seen = new Date(brain.last_seen_at * 1000);
  return t("live.brainOfflineLastSeen", { time: seen.toLocaleString(undefined, { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }) });
}

async function updateLiveBrainConfig(brainId, patch) {
  try {
    await apiFetch(`/api/live/brains/${encodeURIComponent(brainId)}`, { method: "PATCH", body: JSON.stringify(patch) });
    showToast(t("live.brainCfgUpdatedToast", { id: brainId }), "success");
  } catch (err) {
    showToast(t("live.brainCfgFailedToast", { message: err.message }), "error");
  }
  await refreshLiveSnapshot({ silent: true });
  renderInspector();
}

function isLiveRunOpen(run) {
  if (!run || !run._live || run.archived_at) return false;
  const st = String(run.raw_status || "");
  return st === "ACTIVE" || st === "PLANNING" || st === "VERIFYING" || st.startsWith("PAUSED_");
}

const BRAIN_RECENT_WINDOW_SEC = 600;

const brainManagedUiState = {
  pending: new Set(),
  errors: new Map(),
  draftWorkdirs: new Map(),
  pollTimers: new Map(),
};

async function setLiveBrainManaged(brainId, enabled, workdir = null) {
  if (!brainId || brainManagedUiState.pending.has(brainId)) return;
  const cleanDir = typeof workdir === "string" ? workdir.trim() : "";
  brainManagedUiState.pending.add(brainId);
  brainManagedUiState.errors.delete(brainId);
  renderInspector();
  try {
    const res = await apiFetch(`/api/live/brains/${encodeURIComponent(brainId)}/managed`, {
      method: "PUT",
      body: JSON.stringify({
        enabled: Boolean(enabled),
        workdir: enabled && cleanDir ? cleanDir : null,
      }),
    });
    if (enabled && cleanDir) {
      brainManagedUiState.draftWorkdirs.set(brainId, cleanDir);
    }
    showToast(
      enabled ? t("live.brainManagedStartReq", { id: brainId }) : t("live.brainManagedStopReq", { id: brainId }),
      "info"
    );
    if (res?.instructions_published === false) showToast(t("live.brainNoInstructions"), "warn");
    await refreshLiveSnapshot({ silent: true });
    renderInspector();

    if (res?.diag_id && res.status === "PENDING") {
      const prevTimer = brainManagedUiState.pollTimers.get(brainId);
      if (prevTimer) clearInterval(prevTimer);
      let ticks = 0;
      const timer = setInterval(async () => {
        ticks += 1;
        try {
          const latest = await apiFetch(`/api/live/diagnostics/${encodeURIComponent(res.diag_id)}`);
          if (latest.status === "PASSED" || latest.status === "FAILED" || ticks >= 45) {
            clearInterval(timer);
            brainManagedUiState.pollTimers.delete(brainId);
            await refreshLiveSnapshot({ silent: true });
            renderInspector();
            const updated = (appState.live.brains || []).find((b) => b.brain_id === brainId);
            if (updated?.driver_state === "RUNNING") {
              showToast(t("live.brainManagedRunningToast", { id: brainId }), "success");
            } else if (updated?.driver_state === "STOPPED") {
              showToast(t("live.brainManagedStoppedToast", { id: brainId }), "success");
            } else if (updated?.driver_detail) {
              showToast(updated.driver_detail, "warn");
            }
          }
        } catch {
          clearInterval(timer);
          brainManagedUiState.pollTimers.delete(brainId);
        }
      }, 650);
      brainManagedUiState.pollTimers.set(brainId, timer);
    }
  } catch (err) {
    brainManagedUiState.errors.set(brainId, err.message);
    showToast(err.message, "error");
    await refreshLiveSnapshot({ silent: true });
  } finally {
    brainManagedUiState.pending.delete(brainId);
    renderInspector();
  }
}

function getRunOwnerMeta(run) {
  const ownerBrainId = run?.owner_brain_id ? String(run.owner_brain_id) : null;
  if (!ownerBrainId) {
    return {
      ownerBrainId: null,
      ownerLabel: t("live.ownerOperator"),
      statusLabel: "",
      statusPillClass: "",
      statusTitle: "",
      driverDetail: "",
      brainDisconnected: false,
      pendingPlanDisconnectedHint: "",
    };
  }
  const lastSeen = typeof run.last_seen_at === "number" && Number.isFinite(run.last_seen_at) ? run.last_seen_at : null;
  const ageSec = lastSeen !== null ? Date.now() / 1000 - lastSeen : Infinity;
  const recent = lastSeen !== null && ageSec <= BRAIN_RECENT_WINDOW_SEC;
  const liveBrain = (appState.live.brains || []).find((b) => b.brain_id === ownerBrainId) || null;
  const driver = getBrainDriverInfo(liveBrain, { recent, lastSeenAt: lastSeen });
  const hasTasks = Array.isArray(run?.tasks) && run.tasks.length > 0;
  let pendingPlanDisconnectedHint = "";
  if (driver.showDetail && driver.detail) {
    pendingPlanDisconnectedHint = `${driver.label}：${driver.detail}`;
  } else if (driver.isDisconnected && !hasTasks) {
    pendingPlanDisconnectedHint = t("live.pendingPlanDisconnected");
  }
  return {
    ownerBrainId,
    ownerLabel: t("live.ownerBrain", { id: ownerBrainId }),
    statusLabel: driver.label,
    statusPillClass: driver.pillClass,
    statusTitle: driver.title,
    driverDetail: driver.showDetail ? driver.detail : "",
    brainDisconnected: driver.isDisconnected,
    pendingPlanDisconnectedHint,
  };
}

const RUN_AUTONOMY_META = {
  suggest: {
    get label() { return t("live.autonomy.suggestLabel"); },
    get desc() { return t("dm.autonomy.suggestDesc"); },
  },
  semi: {
    get label() { return t("live.autonomy.semiLabel"); },
    get desc() { return t("dm.autonomy.semiDesc"); },
  },
  full: {
    get label() { return t("live.autonomy.fullLabel"); },
    get desc() { return t("dm.autonomy.fullDesc"); },
  },
};

function runAutonomySelectHtml(run) {
  if (!run?._live) return "";
  const current = RUN_AUTONOMY_META[run.autonomy] ? run.autonomy : "semi";
  const curMeta = RUN_AUTONOMY_META[current];
  const disabled = run.archived_at ? "disabled" : "";
  const opts = ["suggest", "semi", "full"]
    .map((key) => {
      const m = RUN_AUTONOMY_META[key];
      return `<option value="${key}" ${current === key ? "selected" : ""}>${esc(t("run.autonomyMeta", { label: m.label }))}</option>`;
    })
    .join("");
  return `<select class="run-autonomy-select" data-run-autonomy="${esc(run.id)}" title="${esc(t("live.autonomyTitle", { label: curMeta.label, desc: curMeta.desc }))}" aria-label="${esc(t("live.autonomyAria"))}" ${disabled}>${opts}</select>`;
}

async function updateLiveRunAutonomy(runId, autonomy, selectEl = null) {
  const prevRun = (appState.live.mappedRuns || []).find((r) => r.id === runId);
  const prevVal = prevRun?.autonomy || "semi";
  try {
    const res = await apiFetch(`/api/live/runs/${encodeURIComponent(runId)}/autonomy`, {
      method: "PUT",
      body: JSON.stringify({ autonomy }),
    });
    const label = RUN_AUTONOMY_META[res?.autonomy || autonomy]?.label || autonomy;
    showToast(t("live.autonomyUpdatedToast", { id: runId, label }), "success");
    await refreshLiveSnapshot({ silent: true });
    return res;
  } catch (err) {
    if (selectEl) selectEl.value = prevVal;
    showToast(t("live.autonomyUpdateFailedToast", { message: err.message }), "error");
    return null;
  }
}

async function approveLiveRunDag(runId, taskIds = null) {
  try {
    const body = Array.isArray(taskIds) && taskIds.length ? { task_ids: taskIds } : {};
    const res = await apiFetch(`/api/live/runs/${encodeURIComponent(runId)}/approve-dag`, {
      method: "POST",
      body: JSON.stringify(body),
    });
    const approvedCount = (res?.approved_task_ids || []).length;
    const queuedCount = (res?.queued_task_ids || []).length;
    showToast(t("live.dagApprovedToast", { approved: approvedCount, queued: queuedCount }), "success");
    appState.live.selectedTaskDetail = null;
    await refreshLiveSnapshot({ silent: true });
    return res;
  } catch (err) {
    showToast(t("live.dagApproveFailedToast", { message: err.message }), "error");
    return null;
  }
}

async function rejectLiveRunDag(runId) {
  const feedback = prompt(t("live.dagRejectPrompt"), "");
  if (feedback === null) return null;
  const trimmed = feedback.trim();
  if (!trimmed) {
    showToast(t("live.dagRejectEmptyToast"), "warn");
    return null;
  }
  try {
    const res = await apiFetch(`/api/live/runs/${encodeURIComponent(runId)}/reject-dag`, {
      method: "POST",
      body: JSON.stringify({ feedback: trimmed }),
    });
    const droppedCount = (res?.dropped_task_ids || []).length;
    showToast(t("live.dagRejectedToast", { count: droppedCount }), "warn");
    appState.live.selectedTaskDetail = null;
    await refreshLiveSnapshot({ silent: true });
    return res;
  } catch (err) {
    showToast(t("live.dagRejectFailedToast", { message: err.message }), "error");
    return null;
  }
}

function escalationCalloutHtml(needsOperator, reasons = []) {
  if (!needsOperator) return "";
  const list = Array.isArray(reasons) ? reasons.filter(Boolean) : [];
  return `
    <div class="escalation-callout">
      <div class="escalation-callout-title">${esc(t("dag.needsOperatorPill"))}</div>
      ${
        list.length
          ? `<ul class="escalation-callout-list">${list.map((r) => `<li>${esc(r)}</li>`).join("")}</ul>`
          : `<div>${esc(t("live.escalationDefaultBody"))}</div>`
      }
    </div>
  `;
}

async function cancelLiveRun(runId) {
  const reason = prompt(t("live.cancelRunPrompt"), "Cancelled in Topology Studio");
  if (reason === null) return;
  try {
    await apiFetch(`/api/live/runs/${encodeURIComponent(runId)}/cancel`, {
      method: "POST",
      body: JSON.stringify({ reason: reason.trim() || "Cancelled in Topology Studio" }),
    });
    showToast(t("live.runCancelledToast", { id: runId }), "success");
    await refreshLiveSnapshot({ silent: true });
  } catch (err) {
    showToast(t("live.runCancelFailedToast", { message: err.message }), "error");
  }
}

async function finishLiveRun(runId) {
  const reason = prompt(t("live.finishRunPrompt"), "");
  if (reason === null || !reason.trim()) return;
  try {
    await apiFetch(`/api/live/runs/${encodeURIComponent(runId)}/finish`, {
      method: "POST",
      body: JSON.stringify({ reason: reason.trim() }),
    });
    showToast(t("live.runFinishedToast", { id: runId }), "success");
    await refreshLiveSnapshot({ silent: true });
  } catch (err) {
    showToast(t("live.runFinishFailedToast", { message: err.message }), "error");
  }
}

async function archiveLiveRun(runId, archived) {
  try {
    await apiFetch(`/api/live/runs/${encodeURIComponent(runId)}/archive`, {
      method: "POST",
      body: JSON.stringify({ archived: Boolean(archived) }),
    });
    showToast(archived ? t("live.runArchivedToast", { id: runId }) : t("live.runUnarchivedToast", { id: runId }), "success");
    if (archived && !appState.live.includeArchived && appState.focusedRunId === runId) {
      appState.focusedRunId = null;
    }
    await refreshLiveSnapshot({ silent: true });
  } catch (err) {
    showToast(t("live.runArchiveFailedToast", { action: archived ? t("run.menuArchive") : t("run.menuUnarchive"), message: err.message }), "error");
  }
}

async function archiveLiveTask(taskId, archived) {
  try {
    await apiFetch(`/api/live/tasks/${encodeURIComponent(taskId)}/archive`, {
      method: "POST",
      body: JSON.stringify({ archived: Boolean(archived) }),
    });
    showToast(archived ? t("live.taskArchivedToast", { id: taskId }) : t("live.taskUnarchivedToast", { id: taskId }), "success");
    if (archived && !appState.live.includeArchived && appState.selection?.type === "task" && appState.selection.taskId === taskId) {
      if (typeof closeTaskDrawer === "function") closeTaskDrawer({ render: false });
      else appState.selection = null;
    }
    await refreshLiveSnapshot({ silent: true });
  } catch (err) {
    showToast(t("live.taskArchiveFailedToast", { action: archived ? t("run.menuArchive") : t("run.menuUnarchive"), message: err.message }), "error");
  }
}

/** F69: delete an ended exploration's branch. Only the operator can; the Broker refuses while a task continues it. */
async function deleteExplorationBranch(taskId) {
  if (!confirm(t("explore.deleteConfirm", { id: taskId }))) return;
  try {
    const res = await apiFetch(`/api/live/tasks/${encodeURIComponent(taskId)}/exploration-branch/delete`, {
      method: "POST",
      body: JSON.stringify({ project_id: appState.live.projectId }),
    });
    const failed = res?.failed || [];
    showToast(failed.length ? t("explore.deleteFailedToast", { message: failed.join(", ") }) : t("explore.deletedToast", { id: taskId }), failed.length ? "error" : "success");
    appState.live.selectedTaskDetail = null;
    await refreshLiveSnapshot({ silent: true });
    renderAll({ forceInspector: true });
  } catch (err) {
    showToast(t("explore.deleteFailedToast", { message: err.message }), "error");
  }
}

async function archiveLiveProject(projectId, archived) {
  try {
    await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/archive`, {
      method: "POST",
      body: JSON.stringify({ archived: Boolean(archived) }),
    });
    showToast(archived ? t("live.projectArchivedToast", { id: projectId }) : t("live.projectUnarchivedToast", { id: projectId }), "success");
    await refreshLiveSnapshot({ silent: true });
    renderAll({ forceInspector: true });
  } catch (err) {
    showToast(t("live.projectArchiveFailedToast", { action: archived ? t("run.menuArchive") : t("run.menuUnarchive"), message: err.message }), "error");
  }
}

function disconnectLiveSse() {
  if (appState.live.eventSource) {
    appState.live.eventSource.close();
    appState.live.eventSource = null;
  }
  clearTimeout(appState.live.sseRefreshTimer);
  clearInterval(appState.live.pollTimer);
  appState.live.pollTimer = null;
}

function getActiveSessionTaskRef() {
  if (appState.selection?.type === "task") {
    appState.lastTaskRef = { runId: appState.selection.runId, taskId: appState.selection.taskId };
    return appState.lastTaskRef;
  }
  return appState.lastTaskRef;
}

function computeTaskDetailFingerprint(detail) {
  if (!detail) return "null";
  const t = detail.task || {};
  const evts = detail.events || [];
  const atts = detail.attempts || [];
  const logs = detail.logs || [];
  const lastEvt = evts[evts.length - 1];
  const latestAtt = atts[0] || {};
  return [
    t.task_id || "",
    t.status || "",
    t.attempt_no || 0,
    t.target_agent || "",
    t.updated_at || "",
    JSON.stringify(t.waiting || null),
    JSON.stringify(t.progress || null),
    evts.length,
    lastEvt?.seq || 0,
    atts.length,
    latestAtt.status || "",
    (latestAtt.report?.summary || "").length,
    logs.length,
    logs.map((l) => `${l.artifact_id}:${l.content?.length || 0}`).join(","),
  ].join("|");
}

function connectLiveSse() {
  disconnectLiveSse();
  if (!appState.live.connected) return;
  const pid = appState.live.projectId;
  const url = pid ? `/api/live/events?project_id=${encodeURIComponent(pid)}` : "/api/live/events";
  const es = new EventSource(url);
  appState.live.eventSource = es;

  let pendingTaskRefresh = false;
  const scheduleRefresh = (evtType) => {
    if (evtType !== "worker.online") pendingTaskRefresh = true;
    clearTimeout(appState.live.sseRefreshTimer);
    appState.live.sseRefreshTimer = setTimeout(async () => {
      const shouldRefreshTask = pendingTaskRefresh;
      pendingTaskRefresh = false;
      await refreshLiveSnapshot({ silent: true });
      if (shouldRefreshTask) {
        const ref = getActiveSessionTaskRef();
        if (ref && (appState.taskSessionOpen || appState.selection?.type === "task")) {
          const found = findRunAndTask(ref.runId, ref.taskId);
          if (found?.task?._live) {
            loadLiveTaskDetail(found.task.id, "sse", { force: true });
          }
        }
      }
      if (appState.nodeHub.open) refreshNodeHubData({ silent: true });
    }, 650);
  };

  for (const evtType of BROKER_SSE_EVENT_TYPES) {
    es.addEventListener(evtType, () => scheduleRefresh(evtType));
  }
  // F49: the open project's timer rules change when a rule fires or stops, and when a run it opened ends.
  for (const evtType of ["timer_rule.fired", "timer_rule.disabled", "run.completed", "run.aborted"]) {
    es.addEventListener(evtType, () => {
      if (typeof refreshOpenTimerRules === "function") refreshOpenTimerRules();
    });
  }
  es.addEventListener("brain.reply", (e) => {
    if (typeof handleLiveBrainMessageEvent === "function") {
      handleLiveBrainMessageEvent(e.data);
    }
    scheduleRefresh("brain.reply");
    // F76: a Brain records a note during a turn and says so in its reply; no event carries the note itself.
    if (typeof refreshOpenMemory === "function") refreshOpenMemory();
  });
  es.addEventListener("brain.message", (e) => {
    if (typeof handleLiveBrainMessageEvent === "function") {
      handleLiveBrainMessageEvent(e.data);
    }
  });
  es.onerror = () => {
    // Browser EventSource retries automatically; keep fallback polling resilient
  };
  appState.live.pollTimer = setInterval(async () => {
    await refreshLiveSnapshot({ silent: true });
    const ref = getActiveSessionTaskRef();
    if (ref && (appState.taskSessionOpen || appState.selection?.type === "task")) {
      const found = findRunAndTask(ref.runId, ref.taskId);
      if (found?.task?._live && ["RUNNING", "LEASED", "QUEUED"].includes(found.task.raw_status || "")) {
        loadLiveTaskDetail(found.task.id, "poll", { force: true });
      }
    }
  }, 6000);
}

/** Reconnect to the Broker: refresh the snapshot and restart the event stream (or keep showing 断线). */
async function reconnectBroker({ quiet = false } = {}) {
  const snap = await refreshLiveSnapshot({ silent: quiet });
  if (snap?.connected) {
    connectLiveSse();
    if (!quiet) showToast(t("live.brokerConnectedToast"), "success");
  } else {
    disconnectLiveSse();
    renderAll();
    if (!quiet && snap) showToast(t("live.brokerNotReadyToast", { reason: snap.reason || t("live.unknownReason") }), "warn");
  }
}

async function loadLiveTaskDetail(taskId, key, { force = false } = {}) {
  if (appState.live.loadingTaskKey === taskId) return;
  if (!force && appState.live.selectedTaskDetail?.taskId === taskId && appState.live.selectedTaskDetail?.data) {
    return;
  }
  appState.live.loadingTaskKey = taskId;
  const prev = appState.live.selectedTaskDetail;
  let changed = true;
  try {
    const data = await apiFetch(`/api/live/tasks/${encodeURIComponent(taskId)}`);
    const fp = computeTaskDetailFingerprint(data);
    changed = !(prev && prev.taskId === taskId && prev.fp === fp && !prev.error);
    appState.live.selectedTaskDetail = { key, taskId, fp, data };
  } catch (err) {
    appState.live.selectedTaskDetail = { key, taskId, fp: `err:${err.message}`, error: err.message };
    changed = true;
  } finally {
    appState.live.loadingTaskKey = null;
  }
  if (!changed) return;
  if (appState.selection?.type === "task" && appState.selection.taskId === taskId) {
    if (typeof renderTaskDrawer === "function") {
      renderTaskDrawer();
    }
  }
  const ref = getActiveSessionTaskRef();
  if (appState.taskSessionOpen && ref?.taskId === taskId && typeof renderTaskSessionModal === "function") {
    renderTaskSessionModal();
  }
}

function isLastOpenTaskInRun(taskId) {
  const runs = appState.live.mappedRuns || [];
  const parentRun = runs.find((r) => (r.tasks || []).some((t) => t.id === taskId));
  if (!parentRun) return false;
  const openTasks = (parentRun.tasks || []).filter(
    (t) => !LIVE_TERMINAL_TASK_STATUSES.includes(t.raw_status || t.status)
  );
  return openTasks.length === 1 && openTasks[0].id === taskId;
}

async function runLiveTaskAction(taskId, action, extra = {}) {
  const skipPrompt = Boolean(extra.skipPrompt);
  const cleanExtra = { ...extra };
  delete cleanExtra.skipPrompt;
  let payload = { project_id: appState.live.projectId, canvas_id: getActiveCanvas()?.id, ...cleanExtra };
  if (action === "accept") {
    payload.review_summary = payload.review_summary || "Accepted in Topology Studio";
  } else if (action === "reject" && !skipPrompt) {
    const feedback = prompt(t("live.rejectTaskPrompt"), "Verification or code review requested changes.");
    if (feedback === null) return;
    payload.review_feedback = feedback.trim() || "Changes requested in Studio";
  } else if (action === "retry" && !skipPrompt) {
    const note = prompt(t(payload.from_base ? "live.retryBasePrompt" : "live.retryTaskPrompt"), "");
    if (note === null) return;
    if (note.trim()) payload.note = note.trim();
  } else if (action === "drop" && !skipPrompt) {
    const lastTaskNote = isLastOpenTaskInRun(taskId)
      ? t("live.dropLastTaskNote")
      : "";
    const reason = prompt(
      t("live.dropTaskPrompt", { lastNote: lastTaskNote }),
      t("live.dropDefaultReason")
    );
    if (reason === null) return;
    payload.reason = reason.trim() || "Dropped in Topology Studio";
  }
  try {
    const res = await apiFetch(`/api/live/tasks/${encodeURIComponent(taskId)}/${action}`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (action === "accept" && res?.status === "NEEDS_CROSS_REVIEW") {
      const reasons = (res.reasons || []).join("\n");
      if (!payload.skip_cross_review && confirm(t("live.crossReviewSkipConfirm", { reasons }))) {
        return runLiveTaskAction(taskId, "accept", { ...cleanExtra, skip_cross_review: true });
      }
      showToast(t("live.keptInReviewToast"), "info");
      return res;
    }
    appState.live.selectedTaskDetail = null;
    await refreshLiveSnapshot({ silent: true });

    if (action === "continue" && res?.mode === "derived_new_task" && res.task_id) {
      appState.selection = { type: "task", runId: res.run_id, taskId: res.task_id };
      appState.lastTaskRef = { runId: res.run_id, taskId: res.task_id };
      if (typeof openTaskSessionModal === "function") {
        openTaskSessionModal(res.run_id, res.task_id);
      } else {
        renderAll({ forceInspector: true });
        loadLiveTaskDetail(res.task_id, `derived:${Date.now()}`, { force: true });
      }
      showToast(
        t("live.derivedFollowupToast", {
          id: res.task_id,
          session: res.resumed_session_id ? t("live.derivedFollowupSession", { shortId: res.resumed_session_id.slice(0, 8) }) : "",
        }),
        "success"
      );
      return res;
    }

    let msg = t("live.taskActionDone", { id: taskId });
    if (action === "accept") {
      msg = res?.status === "MERGE_VERIFYING"
        ? t("live.taskMergeVerifyingToast", {
            id: taskId,
            queued: res.check_status === "QUEUED" ? t("live.taskMergeQueuedNote") : "",
          })
        : res?.exploration
          ? t("explore.acceptedToast", { id: taskId })
        : res?.merged === false
          ? t("live.taskNotMergedToast", { id: taskId, detail: res.error || (res.conflict_files || []).join(", ") || t("taskStatus.MERGE_CONFLICT") })
          : t("live.taskAcceptedToast", { id: taskId });
    }
    else if (action === "retry") {
      // B163: say where the next attempt starts, as the Broker planned it.
      const start = taskStartText(res?.start);
      msg = start ? t("live.taskRetriedStartToast", { id: taskId, start }) : t("live.taskRetriedToast", { id: taskId });
    } else if (action === "reject") {
      const start = taskStartText(res?.start);
      msg = res?.status === "FAILED_EXHAUSTED"
        ? t("live.taskRejectedExhaustedToast", { id: taskId })  // nothing was queued: do not say it was
        : start ? t("live.taskRejectedStartToast", { id: taskId, start }) : t("live.taskRejectedToast", { id: taskId });
    }
    else if (action === "drop") {
      const depWarn = res?.blocked_dependents?.length ? t("live.taskDropDepsNote", { deps: res.blocked_dependents.join(", ") }) : "";
      msg = t("live.taskDroppedToast", { id: taskId, deps: depWarn });
    } else if (action === "continue") {
      msg = t("live.taskContinuedToast", {
        id: taskId,
        n: res?.new_attempt_no || "?",
        resume: res?.resumed_session_id ? ` · resume ${res.resumed_session_id.slice(0, 8)}` : "",
      });
    }
    showToast(msg, action === "drop" ? "warn" : "success");
    if (appState.taskSessionOpen) {
      loadLiveTaskDetail(taskId, `${taskId}:reload:${Date.now()}`, { force: true });
    }
    return res;
  } catch (err) {
    showToast(t("inbox.toastActionFailed", { message: err.message }), "error");
    return null;
  }
}

async function resumeLiveCircuit(targetRunId = null) {
  const runs = getCanvasRuns();
  const pausedRun =
    (targetRunId ? runs.find((r) => r.id === targetRunId) : null) ||
    runs.find((r) => ["PAUSED_CIRCUIT_OPEN", "PAUSED_ENVIRONMENT"].includes(r.raw_status)) ||
    (targetRunId ? { id: targetRunId, code: targetRunId } : runs[0]);
  if (!pausedRun) {
    showToast(t("live.noResumableRunToast"), "warn");
    return;
  }
  const limit = appState.live.snapshot?.max_total_attempts_per_run;
  try {
    const result = await apiFetch(`/api/live/runs/${encodeURIComponent(pausedRun.id)}/resume`, {
      method: "POST",
      body: JSON.stringify({ project_id: appState.live.projectId, canvas_id: getActiveCanvas()?.id, reset_counters: true }),
    });
    await refreshLiveSnapshot({ silent: true });
    const used = result?.attempt_budget_used;
    const budget = used != null && limit != null ? ` (${used}/${limit})` : "";
    showToast(t("live.circuitResumedToast", { code: pausedRun.code }) + budget, "success");
  } catch (err) {
    showToast(t("live.resumeFailedToast", { message: err.message }), "error");
  }
}

function getCanvasAgentRoleInfo(agent) {
  const canvas = getActiveCanvas();
  const invAgents = new Set((appState.data?.inventory?.agents || []).map((a) => a.id));
  const downstreamIds = [];
  for (const edge of canvas?.edges || []) {
    if (!["delegate", "peer", "review-only"].includes(edge.permission || "")) continue;
    if (edge.source === agent.id && invAgents.has(edge.target) && edge.target !== agent.id && !downstreamIds.includes(edge.target)) {
      downstreamIds.push(edge.target);
    } else if (
      edge.target === agent.id &&
      edge.direction === "bidirectional" &&
      invAgents.has(edge.source) &&
      edge.source !== agent.id &&
      !downstreamIds.includes(edge.source)
    ) {
      downstreamIds.push(edge.source);
    }
  }
  const explicitRole = agent.role || "auto";
  const isBrain =
    explicitRole === "brain"
      ? true
      : explicitRole === "worker"
      ? false
      : agent.provider?.type === "claude_code" || downstreamIds.length > 0;
  return {
    explicitRole,
    isBrain,
    downstreamIds,
    brainReady: Boolean(agent.brain_ready),
  };
}

function brainIdentityHtml(brain, agent = null) {
  if (!brain) {
    return `<div class="text-xs muted" style="margin-bottom:7px">${esc(t("live.brainNotActivatedHint"))}</div>`;
  }
  const disabled = brain.revoked_at ? "disabled" : "";
  const driver = getBrainDriverInfo(brain, null, { agent });
  const isPending = brainManagedUiState.pending.has(brain.brain_id);
  const wakePending = _brainWakeInFlight.has(brain.brain_id);
  const canWake = Boolean(brain.stalled && !brain.revoked_at && appState.live.connected);
  const managedDisabled = brain.revoked_at || !appState.live.connected || isPending ? "disabled" : "";
  const workdirVal = brainManagedUiState.draftWorkdirs.has(brain.brain_id)
    ? brainManagedUiState.draftWorkdirs.get(brain.brain_id)
    : brain.managed_workdir || agent?.brain_dir || "";
  const managedError = brainManagedUiState.errors.get(brain.brain_id) || "";
  const canRetryStart = Boolean(
    brain.managed &&
      ["FAILED", "NEEDS_TRUST", "CIRCUIT_OPEN"].includes(brain.driver_state || "") &&
      !brain.revoked_at &&
      appState.live.connected &&
      !isPending
  );
  const attachCmd = brain.short_id ? brain.attach_command || `claude attach ${brain.short_id}` : "";
  const detailCls = driver.state === "FAILED" ? "is-error" : "is-warn";

  return `
    <div class="text-xs" style="margin-bottom:7px;line-height:1.6">
      ${t("live.brainIdentitySummary", { id: esc(brain.brain_id), presence: esc(brainPresenceLabel(brain)), projects: esc((brain.project_ids || []).join(", ")) })}
      <div style="display:flex;flex-wrap:wrap;gap:4px 12px;margin-top:4px">
        <label class="checkbox-label" title="${esc(t("live.allowSelfEditTitle"))}">
          <input type="checkbox" data-brain-flag="allow_self_edit" data-brain-id="${esc(brain.brain_id)}" ${brain.allow_self_edit ? "checked" : ""} ${disabled} />
          <span>${esc(t("live.allowSelfEditLabel"))}</span>
        </label>
        <label class="checkbox-label" title="${esc(t("live.allowSelfApproveTitle"))}">
          <input type="checkbox" data-brain-flag="allow_self_approve" data-brain-id="${esc(brain.brain_id)}" ${brain.allow_self_approve ? "checked" : ""} ${disabled} />
          <span>${esc(t("live.allowSelfApproveLabel"))}</span>
        </label>
        <label class="checkbox-label" title="${esc(t("live.allowEffortChoiceTitle"))}">
          <input type="checkbox" data-brain-flag="allow_effort_choice" data-brain-id="${esc(brain.brain_id)}" ${brain.allow_effort_choice ? "checked" : ""} ${disabled} />
          <span>${esc(t("live.allowEffortChoiceLabel"))}</span>
        </label>
      </div>
    </div>
    <div class="brain-managed-box">
      <div class="brain-managed-head">
        <label class="checkbox-label" title="${esc(t("live.managedToggleTitle"))}">
          <input type="checkbox" id="chk-brain-managed" role="switch" data-brain-managed-id="${esc(brain.brain_id)}" ${brain.managed ? "checked" : ""} ${managedDisabled} />
          <span><strong>${esc(brain.driver_mode === "turns" ? t("live.managedTurnsLabel") : t("live.brainRunning"))}</strong>${isPending ? esc(t("live.managedPendingSuffix")) : ""}</span>
        </label>
        <span class="pill ${esc(driver.pillClass)}" title="${esc(driver.title)}">${esc(t("live.driverPill", { label: driver.label }))}</span>
      </div>
      <div class="form-group" style="margin:6px 0 0">
        <label class="form-label" for="inp-brain-managed-workdir">${esc(t("live.managedWorkdirLabel"))}</label>
        <input id="inp-brain-managed-workdir" class="input" data-brain-managed-workdir-id="${esc(brain.brain_id)}" placeholder="${esc(agent?.brain_dir || "/home/you/project")}" value="${esc(workdirVal)}" ${brain.revoked_at ? "disabled" : ""} />
      </div>
      ${
        driver.showDetail && driver.detail
          ? `<div class="brain-driver-detail ${detailCls}" role="status">
              <div><strong>${esc(driver.label)}</strong>：${esc(driver.detail)}</div>
              ${canRetryStart ? `<button type="button" id="btn-retry-brain-managed" class="btn btn-secondary btn-xs" data-brain-managed-retry="${esc(brain.brain_id)}" style="margin-top:5px">${esc(brain.driver_mode === "turns" ? t("live.retryManagedTurns") : t("live.retryManagedBg"))}</button>` : ""}
              ${canWake ? `<button type="button" id="btn-wake-brain" class="btn btn-inbox-primary btn-xs" data-wake-brain="${esc(brain.brain_id)}" style="margin-top:5px" ${wakePending ? "disabled" : ""}>${esc(t("inbox.action.wake_brain"))}</button>` : ""}
            </div>`
          : ""
      }
      ${
        managedError
          ? `<div class="brain-managed-error" role="alert">${esc(managedError)}</div>`
          : ""
      }
      ${
        attachCmd
          ? `<div class="brain-attach-box">
              <div class="brain-attach-head">
                <span class="form-label" style="margin:0">${esc(t("live.attachTitle"))}</span>
                <div style="display:flex;gap:6px">
                  <button type="button" class="btn btn-secondary btn-xs" data-copy-brain-attach="${esc(attachCmd)}">${esc(t("inspInfra.copy"))}</button>
                  <button type="button" class="btn btn-secondary btn-xs" data-open-brain-terminal="${esc(brain.brain_id)}">${esc(t("live.openInTerminalBtn"))}</button>
                </div>
              </div>
              <code class="brain-attach-cmd">${esc(attachCmd)}</code>
              <div class="text-xs muted" style="margin-top:4px">${esc(t("live.attachExitHint"))}</div>
            </div>`
          : ""
      }
    </div>
  `;
}

async function openSessionInTerminal(target, btn = null) {
  const body = target?.brain_id
    ? { brain_id: target.brain_id, launch: true }
    : {
        project_id: target?.project_id,
        task_id: target?.task_id,
        ...(target?.attempt_no != null ? { attempt_no: target.attempt_no } : {}),
        launch: true,
      };
  if (btn) btn.disabled = true;
  try {
    const res = await apiFetch("/api/live/sessions/terminal", {
      method: "POST",
      body: JSON.stringify(body),
    });
    if (res?.launched) {
      showToast(t("live.openedInTerminalToast"), "success");
    } else {
      showToast(res?.reason || t("live.cannotOpenTerminalToast"), "warn");
    }
    return res;
  } catch (err) {
    showToast(err?.message || t("live.openTerminalFailedToast"), "error");
    return null;
  } finally {
    if (btn) btn.disabled = false;
  }
}

if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
  document.addEventListener("click", (e) => {
    const btn = e.target?.closest?.("[data-open-brain-terminal]");
    if (!btn) return;
    const brainId = btn.dataset?.openBrainTerminal || btn.getAttribute?.("data-open-brain-terminal") || "";
    if (!brainId) return;
    openSessionInTerminal({ brain_id: brainId }, btn);
  });
}

/* The node that provisions a Brain card (B122). Activation needs a machine to register the Brain's MCP server on;
 * the card need not be a live executor. The card's own node when it has one (an executor or a configuration with
 * the card's ID, or the node its connector endpoint names), and only while that node is online. Otherwise the one
 * online node. With several online and none named, nobody guesses: the user adds the Brain from the Node Hub on
 * the machine it should run on. */
function chooseBrainActivationNode(agent) {
  const online = (appState.nodeHub.nodes || []).filter((n) => n.node_status === "ONLINE").map((n) => n.node_id);
  const named = resolveAgentWorkerNodeId(agent);
  if (named) return online.includes(named) ? { nodeId: named } : { nodeId: "", reason: "offline", named };
  if (online.length === 1) return { nodeId: online[0] };
  return { nodeId: "", reason: online.length ? "ambiguous" : "none" };
}

/** A Broker identifier made from a card's ID: [a-z0-9][a-z0-9_-]{1,31}. */
function brainIdFrom(value) {
  return String(value || "").toLowerCase().replace(/[^a-z0-9_-]/g, "-").replace(/^[^a-z0-9]+/, "").slice(0, 32);
}

/** B94: a revoked Brain ID stays revoked, so its card continues under the first free `<card ID>-2`, `-3`, ... Free means
 *  that no Brain has it (activating an active one would replace its token) and no other card goes by it
 *  (liveBrainForAgent also matches a Brain by the card's own ID). */
function nextFreeBrainId(agent, brains) {
  const taken = new Set(brains.map((b) => b.brain_id));
  for (const other of appState.data?.inventory?.agents || []) {
    if (other.id === agent.id) continue;
    for (const id of [other.id, other.brain_id]) if (id) taken.add(id).add(brainIdFrom(id));
  }
  const base = brainIdFrom(agent.id) || brainIdFrom(agent.brain_id);
  for (let n = 2; ; n += 1) {
    const suffix = `-${n}`;
    const id = base.slice(0, 32 - suffix.length) + suffix;
    if (!taken.has(id)) return id;
  }
}

/** Cards that got a new Brain ID since the page was loaded. Kept outside the canvas data and drawn from here on every
 *  render, so the polling during activation does not wipe the note. */
const brainNewIdNotes = new Map(); // card ID -> { id, oldId }

function brainNewIdNoteHtml(agent) {
  const note = brainNewIdNotes.get(agent.id);
  if (!note || note.id !== agent.brain_id) return "";
  if ((appState.live.brains || []).some((b) => b.brain_id === note.id && b.revoked_at)) return "";
  return `<div id="brain-new-id-note" class="brain-driver-detail is-warn" role="status">${esc(t("live.brainActivatedNewIdNote", {
    ...note,
    settings: t("insp.advancedConfig"),
    selfEdit: t("live.allowSelfEditLabel"),
    selfApprove: t("live.allowSelfApproveLabel"),
  }))}</div>`;
}

async function provisionAgentAsBrain(agent, agentId) {
  const leavesExecutorRole = agent.role === "worker";
  if (leavesExecutorRole && !confirm(t("live.brainActivateRoleConfirm", { name: agent.name || agent.id }))) return;
  await refreshNodeHubData({ silent: true });
  const choice = chooseBrainActivationNode(agent);
  const nodeId = choice.nodeId;
  if (!nodeId) {
    const key = { offline: "live.brainNodeOfflineToast", ambiguous: "live.brainNodeAmbiguousToast" }[choice.reason];
    showToast(t(key || "live.noOnlineNodeToast", { nodeId: choice.named || "" }), "warn");
    return;
  }
  const cliType =
    agent.provider?.type === "agy"
      ? "agy"
      : agent.provider?.type === "codex"
      ? "codex"
      : agent.provider?.type === "claude_code"
      ? "claude"
      : agent.provider?.type === "dsh"
      ? "dsh"
      : agent.provider?.type === "cursor"
      ? "cursor"
      : "";
  const scope = agent.brain_scope === "project" ? "project" : "user";
  const projectDir = (agent.brain_dir || "").trim();
  if (scope === "project" && !projectDir) {
    showToast(t("live.brainDirRequiredToast"), "warn");
    return;
  }
  const projectId = getCanvasLiveProjectId(getActiveCanvas());
  if (!projectId) {
    showToast(t("live.projectCardRequiredToast"), "warn");
    return;
  }
  try {
    // The Brain identity: lowercase id derived from the agent; the Broker issues its own token to the Worker. The list
    // is fetched anew, since the one in appState may be older than a revocation or than another Brain with that id.
    const { brains } = await apiFetch("/api/live/brains");
    const currentId = brainIdFrom(agent.brain_id || agent.id);
    const revoked = brains.some((b) => b.brain_id === currentId && b.revoked_at);
    const brainId = revoked ? nextFreeBrainId(agent, brains) : currentId;
    const res = await apiFetch(`/api/live/brains/${encodeURIComponent(brainId)}/activate`, {
      method: "POST",
      body: JSON.stringify({
        name: agent.name || brainId,
        project_ids: [projectId],
        node_id: nodeId,
        agent_id: agentId || agent.id,
        broker_url: appState.live.brokerUrl || window.location.origin,
        cli_type: cliType,
        scope,
        project_dir: projectDir || null,
      }),
    });
    if (agent.brain_id !== brainId) {
      agent.brain_id = brainId;
      scheduleSave();
    }
    if (revoked) brainNewIdNotes.set(agent.id, { id: brainId, oldId: currentId });
    appState.nodeHub.activeDiag = res;
    showToast(
      t("live.brainActivatingToast", {
        verb: res.brain_created ? t("live.brainCreatedVerb") : t("live.brainRotatedVerb"),
        brainId,
        projectId,
        nodeId,
      }),
      "info",
    );
    renderInspector();

    clearInterval(appState.nodeHub.diagPollTimer);
    let ticks = 0;
    appState.nodeHub.diagPollTimer = setInterval(async () => {
      ticks += 1;
      try {
        const latest = await apiFetch(`/api/live/diagnostics/${encodeURIComponent(res.diag_id)}`);
        appState.nodeHub.activeDiag = latest;
        if (latest.status === "PASSED" || latest.status === "FAILED" || ticks >= 45) {
          clearInterval(appState.nodeHub.diagPollTimer);
          appState.nodeHub.diagPollTimer = null;
          if (latest.status === "PASSED") {
            agent.brain_ready = true;
            if (!agent.role || agent.role === "auto") agent.role = "brain";
            else if (leavesExecutorRole && agent.role === "worker") {
              agent.role = "brain";
              followPresetPrompt(agent, "executor");
            }
            await saveNow();
            showToast(t("live.brainActivatedToast", { agentId: agent.id }), "success");
          } else if (latest.status === "FAILED") {
            showToast(t("live.brainActivateDiagFailToast", { summary: latest.result?.summary || t("live.checkDiagLog") }), "warn");
          }
          renderAll();
        } else {
          renderInspector();
        }
      } catch {
        clearInterval(appState.nodeHub.diagPollTimer);
        appState.nodeHub.diagPollTimer = null;
      }
    }, 650);
  } catch (err) {
    showToast(t("live.brainActivateFailedToast", { message: err.message }), "error");
  }
}

function inferProviderTypeFromExecutor(ex) {
  if (ex.executor_type === "claude_code") return "claude_code";
  if (ex.executor_type === "codex") return "codex";
  if (ex.executor_type === "agy") return "agy";
  if (ex.executor_type === "dsh") return "dsh";
  if (ex.executor_type === "acp") return "acp";
  if (ex.executor_type === "mock") return "mock";
  const hint = `${ex.agent_id || ""} ${ex.binary || ""} ${ex.name || ""}`.toLowerCase();
  if (hint.includes("cursor")) return "cursor";
  if (hint.includes("aider")) return "aider";
  if (hint.includes("claude")) return "claude_code";
  return "custom_cli";
}

function isWorkerPlacedOnCanvas(workerId) {
  const canvas = getActiveCanvas();
  return Boolean(canvas && (canvas.cards || []).some((card) => card.entity_id === workerId));
}

const CLI_PROGRAM_MODEL_NAMES = new Set([
  "codex",
  "claude",
  "claude_code",
  "agy",
  "antigravity",
  "dsh",
  "mock",
  "custom",
  "custom_cli",
  "cursor",
  "aider",
  "openhands",
  "openai_api",
  "generic_mcp",
  "acp",
]);

function _cliBinaryStem(bin) {
  const raw = String(bin || "").trim();
  if (!raw) return "";
  const base = raw.split(/[\\/]/).pop() || "";
  return base.replace(/\.(exe|cmd|bat|ps1|sh)$/i, "").toLowerCase();
}

function sanitizeModelHint(rawModel, { binary = "", executorType = "", providerType = "" } = {}) {
  const trimmed = String(rawModel || "").trim();
  if (!trimmed) return "";
  const low = trimmed.toLowerCase();
  if (CLI_PROGRAM_MODEL_NAMES.has(low)) return "";
  const binRaw = String(binary || "").trim().toLowerCase();
  const binStem = _cliBinaryStem(binary);
  const exType = String(executorType || "").trim().toLowerCase();
  const pType = String(providerType || "").trim().toLowerCase();
  if ((binRaw && low === binRaw) || (binStem && low === binStem) || (exType && low === exType) || (pType && low === pType)) {
    return "";
  }
  return trimmed;
}

function isRemoteWorkerNode(nodeInfo) {
  if (!nodeInfo || typeof nodeInfo !== "object") return false;
  const netMode = String(nodeInfo.network_mode || "").trim().toLowerCase();
  if (netMode === "tailscale" || netMode === "lan") return true;
  const rawIp = String(nodeInfo.tailscale_ip || "").trim();
  const isLoopback = !rawIp || rawIp === "127.0.0.1" || rawIp === "localhost" || rawIp === "::1";
  return !isLoopback && nodeInfo.is_embedded !== true;
}

function resolveHostEnvIdForNode(nodeId, nodeInfo = null) {
  const envs = appState.data?.inventory?.envs || [];
  const cleanNodeId = String(nodeId || "").trim();
  const isLocalEnv = (e) =>
    typeof isHostLocalEnv === "function" ? isHostLocalEnv(e) : String(e?.env_type || "local").trim().toLowerCase() === "local";
  const byWorkerLocal = envs.find((e) => String(e.worker_node_id || "").trim() === cleanNodeId && isLocalEnv(e));
  if (byWorkerLocal) return byWorkerLocal.id;
  const byWorker = envs.find((e) => String(e.worker_node_id || "").trim() === cleanNodeId);
  if (byWorker) return byWorker.id;
  const byConvention = envs.find((e) => e.id === `env-${cleanNodeId}`);
  if (byConvention) return byConvention.id;
  if (isRemoteWorkerNode(nodeInfo)) return "";
  const localEnv = envs.find((e) => isLocalEnv(e) && (!e.worker_node_id || e.worker_node_id === "broker-local"));
  return localEnv?.id || "";
}

function resolveProbeTargetForExecutor(ex, nodeId, nodeInfo = null) {
  if (isRemoteWorkerNode(nodeInfo)) {
    const rawIp = String(nodeInfo?.tailscale_ip || "").trim();
    const isLoopback = !rawIp || rawIp === "127.0.0.1" || rawIp === "localhost" || rawIp === "::1";
    return !isLoopback ? rawIp : String(nodeId || "").trim();
  }
  return ex?.binary || "";
}

async function addLiveExecutorToCanvas(ex, nodeInfo = null, { closeModal = false } = {}) {
  const wid = ex.agent_id;
  if (!wid || !appState.data) return;
  const canvas = getActiveCanvas();
  if (!canvas) return;

  const nodeId = nodeInfo?.node_id || ex.node_id || "local-node";
  const resolvedNode =
    (nodeInfo && (nodeInfo.network_mode || nodeInfo.tailscale_ip || nodeInfo.is_embedded !== undefined) ? nodeInfo : null) ||
    (appState.nodeHub?.nodes || []).find((n) => n.node_id === nodeId) ||
    nodeInfo ||
    null;
  const hostEnvId = resolveHostEnvIdForNode(nodeId, resolvedNode);
  const isRemote = isRemoteWorkerNode(resolvedNode);

  let agent = (appState.data.inventory.agents || []).find((a) => a.id === wid);
  if (!agent) {
    const pType = inferProviderTypeFromExecutor(ex);
    const displayType =
      ex.executor_type && ex.executor_type !== "custom"
        ? ex.executor_type
        : pType !== "custom_cli"
        ? pType
        : ex.executor_type || "custom";
    const displayLabel = ex.name ? `${ex.name} (${wid})` : `${wid} (${displayType})`;
    agent = {
      id: wid,
      kind: "agent",
      name: displayLabel,
      summary_hint: t("live.mountedAgentHint", { nodeId, type: displayType }),
      provider: {
        type: pType,
        model_hint: sanitizeModelHint(ex.model_hint, {
          binary: ex.binary,
          executorType: ex.executor_type,
          providerType: pType,
        }),
        custom_command_template: ex.command_template || (ex.command || []).join(" ") || ex.binary || "",
      },
      connector: {
        type: isRemote ? "tailscale_worker" : "local",
        endpoint: `${nodeId}://${wid}`,
        host_env_id: hostEnvId,
        probe_target: resolveProbeTargetForExecutor(ex, nodeId, resolvedNode),
        credential_ref: "",
      },
      visibility_depth: "2",
      base_prompt: "",
    };
    appState.data.inventory.agents.push(agent);
  }

  if (!isWorkerPlacedOnCanvas(wid)) {
    placeCardOnCanvas(canvas, wid, "agent");

    // Auto-wire starter edges from orchestrator and to the primary project card if present
    const invMap = getAllInventoryMap();
    const orchestrator = canvas.cards
      .filter((card) => card.kind === "agent")
      .map((card) => invMap.get(card.entity_id))
      .find((a) => a && (a.role === "brain" || (a.role !== "worker" && a.provider?.type === "claude_code")) && a.id !== wid);
    if (orchestrator && !canvas.edges.some((e) => e.source === orchestrator.id && e.target === wid)) {
      canvas.edges.push({
        id: `e-${Date.now().toString(36)}-d`,
        source: orchestrator.id,
        target: wid,
        direction: "directed",
        permission: "delegate",
        note: t("live.starterDelegateNote"),
      });
    }
    const primaryProjectCard = canvas.cards.find((card) => card.kind === "project");
    if (primaryProjectCard && !canvas.edges.some((e) => e.source === wid && e.target === primaryProjectCard.entity_id)) {
      canvas.edges.push({
        id: `e-${Date.now().toString(36)}-w`,
        source: wid,
        target: primaryProjectCard.entity_id,
        direction: "directed",
        permission: "worktree-rw",
        note: t("live.starterWorktreeNote"),
      });
    }
  }

  appState.selection = { type: "card", id: wid };
  await saveNow();
  if (closeModal) closeNodeHub();
  renderAll();
  if (appState.nodeHub.open) renderNodeHubModal();
  showToast(t("live.addedExecutorToast", { id: wid }), "success");
}
