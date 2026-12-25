/* Topology Studio · Plain-language task status line (§7) and event timeline translation (§6.1). Classic script sharing the global scope; load order is set in index.html. */

/**
 * Pure function mapping a task and optional context to { phase, text, tone }.
 * Strictly follows P1 and §7: unavailable values are omitted, never filled with defaults.
 */
function taskStatusLine(task, ctx = {}) {
  const tk = task || {};
  const detail = ctx?.detail || null;
  const dt = detail?.task || null;
  const rawStatus = String(dt?.status || tk.raw_status || tk.status || "").trim();
  const stage = String(tk.stage || dt?.stage || "").trim();
  const nowDate = ctx?.now instanceof Date ? ctx.now : ctx?.now != null ? new Date(ctx.now) : new Date();
  const nowMs = nowDate.getTime();
  const latestReport = _pickLatestReport(tk, detail);
  const progress =
    (dt?.progress && typeof dt.progress === "object" ? dt.progress : null) ||
    (tk.progress && typeof tk.progress === "object" ? tk.progress : null) ||
    (ctx?.progress && typeof ctx.progress === "object" ? ctx.progress : null);
  const agentLabel = _resolveStatusAgentLabel(tk, dt, ctx);
  const attemptNo = _posInt(dt?.attempt_no ?? tk.attempt_no);
  const listSep = t("common.listSep");
  const commaSep = t("common.commaSep");

  if (rawStatus === "AWAITING_APPROVAL") {
    return { phase: t("ts.phase.plan"), text: t("ts.awaitingApproval"), tone: "signal" };
  }
  if (rawStatus === "PENDING_DEPS" || rawStatus === "BLOCKED_DEPS") {
    const waiting = dt?.waiting !== undefined ? dt.waiting : tk.waiting;
    const depNames = _resolveDepLabels(_resolveDepIds(tk, dt, waiting), ctx?.tasksById);
    if (depNames.length === 1) return { phase: t("ts.phase.plan"), text: t("ts.depSingle", { dep: depNames[0] }), tone: "neutral" };
    if (depNames.length > 1) {
      const quoted = (arr) => arr.map((n) => t("ts.depQuoted", { dep: n })).join(listSep);
      const shown = depNames.length <= 2
        ? quoted(depNames)
        : t("ts.depMany", { shown: quoted(depNames.slice(0, 2)), count: depNames.length });
      return { phase: t("ts.phase.plan"), text: t("ts.depMulti", { deps: shown }), tone: "neutral" };
    }
    return { phase: t("ts.phase.plan"), text: t("ts.depGeneric"), tone: "neutral" };
  }
  if (rawStatus === "QUEUED") {
    const waiting = dt?.waiting !== undefined ? dt.waiting : tk.waiting;
    const waitText = _formatQueuedWaitingText(tk, dt, waiting, ctx, nowDate);
    return { phase: t("ts.phase.plan"), text: waitText || t("ts.queuedSoon"), tone: "neutral" };
  }
  const stageUpper = stage.toUpperCase();
  const startedAt = progress?.started_at ?? ctx?.startedAt ?? detail?.attempts?.[0]?.started_at ?? tk.started_at ?? dt?.started_at;
  if (rawStatus === "LEASED" || (rawStatus === "RUNNING" && stageUpper === "PREPARING_WORKTREE")) {
    const base = agentLabel ? t("ts.preparingWorktreeAgent", { agent: agentLabel }) : t("ts.preparingWorktree");
    const mins = _elapsedMins(startedAt, nowMs);
    return {
      phase: t("ts.phase.work"),
      text: mins !== null ? t("ts.stageElapsed", { base, mins }) : base,
      tone: "neutral",
    };
  }
  if (rawStatus === "RUNNING" && stageUpper === "VERIFYING") {
    const base = t("ts.verifying");
    const mins = _elapsedMins(startedAt, nowMs);
    return {
      phase: t("ts.phase.test"),
      text: mins !== null ? t("ts.stageElapsed", { base, mins }) : base,
      tone: "neutral",
    };
  }
  if (rawStatus === "RUNNING" && progress?.env_wait?.env_id) {
    const wait = progress.env_wait;
    const env = (appState.data?.inventory?.envs || []).find((e) => e.id === wait.env_id)?.name || wait.env_id;
    const mode = t(wait.mode === "exclusive" ? "envLock.exclusive" : "envLock.shared");
    const base = t("ts.envWait", { env, mode });
    const mins = _elapsedMins(wait.since * 1000, nowMs);
    return { phase: t("ts.phase.work"), text: mins !== null ? t("ts.stageElapsed", { base, mins }) : base, tone: "neutral" };
  }
  if (rawStatus === "RUNNING") {
    const base = agentLabel ? t("ts.runningAgent", { agent: agentLabel }) : t("ts.runningGeneric");
    const mins = _elapsedMins(startedAt, nowMs);
    let lead = mins !== null ? t("ts.runningElapsed", { base, mins }) : base;
    if (attemptNo !== null && attemptNo > 1) lead += t("ts.attemptSuffix", { n: attemptNo });
    const parts = [lead];
    const filesChanged = _nonNegInt(progress?.files_changed);
    if (filesChanged !== null) parts.push(t("ts.filesChanged", { count: filesChanged }));
    const idleMins = _resolveProgressIdleMins(progress, nowMs);
    if (idleMins !== null) parts.push(t("ts.idleMins", { mins: idleMins }));
    const isCodingStage = !stageUpper || stageUpper === "EXECUTING_AGENT";
    const isStalled = isCodingStage && Boolean(progress?.stalled);
    if (isStalled) parts.push(t("ts.stalled"));
    return { phase: t("ts.phase.work"), text: parts.join(" · "), tone: isStalled ? "signal" : "neutral" };
  }
  if (rawStatus === "IN_REVIEW") {
    const vRes = _resolveVerifyResults(tk, latestReport);
    const passed = vRes.length > 0 && vRes.every((v) => v.passed === true) ? vRes.length : null;
    const files = _resolveChangedFilesCount(tk, latestReport, ctx);
    const parts = [];
    if (passed !== null) parts.push(t("ts.checksPassed", { count: passed }));
    if (files !== null) parts.push(t("ts.filesChanged", { count: files }));
    return { phase: t("ts.phase.review"), text: parts.length ? parts.join(commaSep) : t("ts.inReviewFallback"), tone: "signal" };
  }
  if (rawStatus === "NEEDS_DECISION") {
    const reason = _resolveDecisionReason(tk, dt, latestReport, ctx);
    return { phase: t("ts.phase.review"), text: reason ? t("ts.needsDecisionWithReason", { reason }) : t("ts.needsDecision"), tone: "signal" };
  }
  if (rawStatus === "MERGE_CONFLICT") {
    return { phase: t("ts.phase.review"), text: t("ts.mergeConflict"), tone: "signal" };
  }
  if (rawStatus === "MERGE_VERIFYING") {
    const mc = ctx?.mergeCheck || tk.merge_check || null;
    const nodeId = typeof mc?.node_id === "string" && mc.node_id.trim() ? mc.node_id.trim() : "";
    const mins = _elapsedMins(mc?.started_at, nowMs);
    const meta = [nodeId, mins === null ? "" : t(mins ? "ts.elapsedMins" : "ts.elapsedUnderMin", { mins })].filter(Boolean);
    return { phase: t("ts.phase.merge"), text: meta.length ? t("ts.mergeVerifyingMeta", { meta: meta.join(commaSep) }) : t("ts.mergeVerifying"), tone: "neutral" };
  }
  if (rawStatus === "ACCEPTED") {
    if (tk.explore) {
      return { phase: t("explore.phase"), text: t(tk.branch_deleted ? "explore.acceptedBranchGone" : "explore.accepted"), tone: "ok" };
    }
    return { phase: t("ts.phase.merge"), text: t("ts.accepted"), tone: "ok" };
  }
  if (rawStatus === "FAILED_EXHAUSTED") {
    const count = attemptNo ?? _posInt(dt?.max_retries ?? tk.max_retries);
    return { phase: "—", text: count !== null ? t("ts.failedExhaustedCount", { count }) : t("ts.failedExhausted"), tone: "danger" };
  }
  if (rawStatus.startsWith("FAILED_")) {
    const reason = _resolveFailureReason(tk, latestReport, ctx);
    const prefix = attemptNo !== null ? t("ts.failedAttemptPrefix", { n: attemptNo }) : t("ts.failedGenericPrefix");
    return { phase: t("ts.phase.work"), text: reason ? t("ts.failedAutoRetryWithReason", { prefix, reason }) : t("ts.failedAutoRetry", { prefix }), tone: "danger" };
  }
  if (rawStatus === "CANCELLED") return { phase: "—", text: t("ts.cancelled"), tone: "neutral" };
  if (rawStatus === "DROPPED") return { phase: "—", text: t("ts.dropped"), tone: "neutral" };
  return { phase: "—", text: rawStatus ? statusText(rawStatus) : t("ts.unknown"), tone: "neutral" };
}

function _posInt(v) { const n = Number(v); return Number.isInteger(n) && n > 0 ? n : null; }
function _nonNegInt(v) { if (v === null || v === undefined || v === "") return null; const n = Number(v); return Number.isInteger(n) && n >= 0 ? n : null; }

function _pickLatestReport(task, detail) {
  const fromDetail = detail?.attempts?.find((a) => a && a.report)?.report;
  return fromDetail || (task?.latest_report && typeof task.latest_report === "object" ? task.latest_report : null) || (task?.report && typeof task.report === "object" ? task.report : null);
}

function _resolveStatusAgentLabel(task, dt, ctx) {
  const agentId = String(dt?.target_agent || task?.target_agent || "").trim();
  if (agentId) return agentId;
  const aid = String(task?.assignee_agent_id || "").trim();
  if (!aid) return "";
  const inv = ctx?.invMap instanceof Map ? ctx.invMap.get(aid) : null;
  return String(inv?.name || aid).trim();
}

function _elapsedMins(startedAt, nowMs) {
  if (startedAt === null || startedAt === undefined || startedAt === "") return null;
  const ms = typeof startedAt === "number" ? startedAt : Date.parse(String(startedAt));
  return Number.isFinite(ms) && Number.isFinite(nowMs) && nowMs >= ms ? Math.floor((nowMs - ms) / 60000) : null;
}

function _resolveProgressIdleMins(progress, nowMs) {
  if (!progress || typeof progress !== "object") return null;
  if (progress.idle_sec !== null && progress.idle_sec !== undefined && progress.idle_sec !== "") {
    const sec = Number(progress.idle_sec);
    if (Number.isFinite(sec) && sec >= 0) return Math.floor(sec / 60);
  }
  return _elapsedMins(progress.last_output_at, nowMs);
}

function _resolveDepIds(task, dt, waiting) {
  if (waiting?.reason === "dependencies" && Array.isArray(waiting.waiting_on) && waiting.waiting_on.length) {
    return waiting.waiting_on.filter(Boolean).map(String);
  }
  const deps = dt?.depends_on || task?.depends_on;
  return Array.isArray(deps) ? deps.filter(Boolean).map(String) : [];
}

function _resolveDepLabels(depIds, tasksById) {
  return depIds.map((id) => {
    const found = tasksById instanceof Map ? tasksById.get(id) : tasksById?.[id];
    const title = typeof found?.title === "string" ? found.title.trim() : "";
    return title || id;
  });
}

function _formatQueuedWaitingText(task, dt, waiting, ctx, nowDate) {
  if (!waiting || typeof waiting !== "object") return "";
  const reason = waiting.reason;
  const agent = String(waiting.agent_id || dt?.target_agent || task?.target_agent || "").trim();
  const fmt = (iso) => (typeof formatWaitingLocalTime === "function" ? formatWaitingLocalTime(iso, nowDate) : "");
  const listSep = t("common.listSep");
  if (reason === "quota") {
    const timeStr = fmt(waiting.resets_at || waiting.not_before);
    const subj = agent ? t("ts.queue.quotaAgent", { agent }) : t("ts.queue.quotaGeneric");
    return timeStr ? t("ts.queue.quotaWithTime", { subj, time: timeStr }) : t("ts.queue.quota", { subj });
  }
  if (reason === "balance") return t("ts.queue.balance", { agent });
  if (reason === "backoff") {
    const timeStr = fmt(waiting.not_before);
    return timeStr ? t("ts.queue.backoffWithTime", { time: timeStr }) : t("ts.queue.backoff");
  }
  if (reason === "dependencies") {
    const names = _resolveDepLabels(Array.isArray(waiting.waiting_on) ? waiting.waiting_on.filter(Boolean).map(String) : [], ctx?.tasksById);
    if (!names.length) return "";
    const label = names.length <= 3
      ? names.join(listSep)
      : t("ts.queue.depsMany", { shown: names.slice(0, 2).join(listSep), count: names.length });
    return t("ts.queue.deps", { label });
  }
  if (reason === "scope_overlap" && waiting.other_task_id) {
    return t("ts.queue.scopeOverlap", { taskId: waiting.other_task_id });
  }
  if (reason === "worker_upgrade_required") return t("ts.queue.workerUpgradeRequired");
  if (reason === "agent_busy") return agent ? t("ts.queue.agentBusy", { agent }) : t("ts.queue.busy");
  if (reason === "agent_offline") return agent ? t("ts.queue.agentOffline", { agent }) : t("ts.queue.offline");
  return "";
}

function _resolveVerifyResults(task, latestReport) {
  if (Array.isArray(latestReport?.verification_results) && latestReport.verification_results.length) return latestReport.verification_results;
  if (Array.isArray(task?.verification) && task.verification.length) return task.verification;
  if (Array.isArray(task?.verification?.results) && task.verification.results.length) return task.verification.results;
  return [];
}

function _resolveChangedFilesCount(task, latestReport, ctx) {
  const fromCtx = _nonNegInt(ctx?.changedFilesCount);
  if (fromCtx !== null) return fromCtx;
  if (Array.isArray(latestReport?.git?.changed_files)) return latestReport.git.changed_files.length;
  const fromTask = _nonNegInt(task?.changed_files_count);
  if (fromTask !== null) return fromTask;
  return Array.isArray(task?.changed_files) ? task.changed_files.length : null;
}

function _resolveDecisionReason(task, dt, latestReport, ctx) {
  if (typeof ctx?.reason === "string" && ctx.reason.trim()) return ctx.reason.trim();
  const reasons = (dt?.escalation_reasons ?? task?.escalation_reasons);
  if (Array.isArray(reasons)) {
    const clean = reasons.map((r) => String(r || "").trim()).filter(Boolean);
    if (clean.length) return clean.join(t("common.semicolonSep"));
  }
  const blockers = Array.isArray(latestReport?.blockers) ? latestReport.blockers.map((b) => String(b || "").trim()).filter(Boolean) : [];
  return blockers[0] || "";
}

function _resolveFailureReason(task, latestReport, ctx) {
  if (typeof ctx?.failureReason === "string" && ctx.failureReason.trim()) return ctx.failureReason.trim();
  const listSep = t("common.listSep");
  const failed = _resolveVerifyResults(task, latestReport).filter((v) => v && !v.skipped && v.passed === false && v.name).map((v) => String(v.name).trim()).filter(Boolean);
  if (failed.length) {
    return failed.length <= 2
      ? t("ts.failureChecks", { names: failed.join(listSep) })
      : t("ts.failureChecksMany", { shown: failed.slice(0, 2).join(listSep), count: failed.length });
  }
  if (typeof task?.failure_reason === "string" && task.failure_reason.trim()) return task.failure_reason.trim();
  const firstLine = String(latestReport?.summary || "").trim().split(/\r?\n/)[0].trim();
  return firstLine ? (firstLine.length > 60 ? `${firstLine.slice(0, 60)}…` : firstLine) : "";
}

/** Translate existing Broker task events into a plain-language Chinese timeline (§6.1). */
function translateTaskEventsToTimeline(events, ctx = {}) {
  const nowDate = ctx?.now instanceof Date ? ctx.now : new Date();
  const items = [];
  for (const ev of Array.isArray(events) ? events : []) {
    if (!ev || typeof ev !== "object") continue;
    const et = String(ev.event_type || "").trim();
    const summary = String(ev.summary || "").trim();
    const p = ev.payload && typeof ev.payload === "object" ? ev.payload : {};
    const agent = String(p.target_agent || p.agent_id || "").trim();
    const att = _posInt(ev.attempt_no ?? p.attempt_no);
    const time = typeof formatWaitingLocalTime === "function" ? formatWaitingLocalTime(ev.occurred_at, nowDate) : String(ev.occurred_at || "").slice(11, 16);
    let text = "", tone = "neutral";

    if (et === "task.created") text = agent ? t("timeline.createdAgent", { agent }) : t("timeline.created");
    else if (et === "task.approved") { text = t("timeline.approved"); tone = "ok"; }
    else if (et === "task.leased") {
      const who = agent ? t("timeline.leasedAgent", { agent }) : t("timeline.leasedGeneric");
      text = att && att > 1 ? t("timeline.leasedAttempt", { n: att, who }) : who;
    } else if (et === "task.progress") {
      const stg = String(p.stage || "").trim();
      if (stg === "PREPARING_WORKTREE") text = t("timeline.preparingWorktree");
      else if (stg === "VERIFYING" || summary.startsWith("Running Verification")) text = att ? t("timeline.verifyingAttempt", { n: att }) : t("timeline.verifying");
      else if (summary.startsWith("Local fast-fix")) text = t("timeline.fastFix");
      else if (summary.startsWith("Pushing branch")) text = t("timeline.pushingBranch");
      else continue;
    } else if (et === "task.submitted") {
      // B162: checks passed, but files outside the task's scope came with it.
      const outside = scopeOutsideText(p.digest?.scope_outside_count, p.digest?.scope_outside_files);
      text = outside ? t("timeline.submittedOutside", { outside }) : t("timeline.submitted");
      tone = "signal";
    }
    else if (et === "task.needs_decision") { text = summary ? t("timeline.needsDecisionWithSummary", { summary }) : t("timeline.needsDecision"); tone = "signal"; }
    else if (et === "task.escalated") { text = summary ? t("timeline.escalatedWithSummary", { summary }) : t("timeline.escalated"); tone = "signal"; }
    else if (et === "task.failed_retryable") { text = att ? t("timeline.failedRetryableAttempt", { n: att }) : t("timeline.failedRetryable"); tone = "danger"; }
    else if (et === "task.permission_granted") text = t("timeline.permissionGranted");
    else if (et === "task.quota_rerouted") { text = t("timeline.quotaRerouted", { from: p.from_agent || "?", to: p.target_agent || "?" }); }
    else if (et === "task.quota_stuck") { text = t("timeline.quotaStuck", { from: p.agent_id || "?", to: p.suggested_agent || "?" }); tone = "signal"; }
    else if (et === "task.quota_wait_released") text = t("timeline.quotaWaitReleased", { agent: agent || "?" });
    else if (et === "task.environment_retry") { text = t("timeline.envRetry"); tone = "danger"; }
    else if (et === "task.failed_exhausted") { text = t("timeline.failedExhausted"); tone = "danger"; }
    else if (et === "task.merge_verifying") text = t("timeline.mergeVerifying");
    else if (et === "task.merge_conflict") { text = t("timeline.mergeConflict"); tone = "signal"; }
    else if (et === "task.accepted") { text = t(p.exploration ? "explore.timelineAccepted" : "timeline.accepted"); tone = "ok"; }
    else if (et === "task.exploration_branch_deleted") text = t("explore.timelineDeleted");
    else if (et === "task.rejected") { text = summary ? t("timeline.rejectedWithSummary", { summary }) : t("timeline.rejected"); tone = "signal"; }
    else if (et === "task.cancelled") text = t("timeline.cancelled");
    else if (et === "task.dropped") text = t("timeline.dropped");
    else if (et === "task.policy_blocked") { text = summary ? t("timeline.policyBlockedWithSummary", { summary }) : t("timeline.policyBlocked"); tone = "danger"; }
    else continue;

    const prev = items[items.length - 1];
    if (prev && prev.text === text && prev.rawType === et) continue;
    items.push({ time, text, tone, rawType: et });
  }
  return items;
}
