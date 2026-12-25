/* Topology Studio · Operator inbox right pane, topbar badge & action dispatch (F37 Step 3 · §4.3). Classic script sharing the global scope; load order is set in index.html. */

const INBOX_ACTION_LABELS = {
  get accept() { return t("inbox.action.accept"); },
  get view_diff() { return t("inbox.action.view_diff"); },
  get open_task() { return t("inbox.action.open_task"); },
  get redo() { return t("inbox.action.redo"); },
  get approve() { return t("inbox.action.approve"); },
  get open_run() { return t("inbox.action.open_run"); },
  get reply() { return t("inbox.action.reply"); },
  get dismiss() { return t("inbox.action.dismiss"); },
  get retry() { return t("inbox.action.retry"); },
  get drop() { return t("inbox.action.drop"); },
  get resume() { return t("inbox.action.resume"); },
  get refresh_account() { return t("inbox.action.refresh_account"); },
  get open_nodes() { return t("inbox.action.open_nodes"); },
  get wake_brain() { return t("inbox.action.wake_brain"); },
  get retry_pr() { return t("chat.action.retryPr"); },
  get enable_rule() { return t("inbox.action.enable_rule"); },
  get promote_note() { return t("inbox.action.promote_note"); },
  get keep_note() { return t("inbox.action.keep_note"); },
  get run_rule_now() { return t("inbox.action.run_rule_now"); },
  get dismiss_fire() { return t("inbox.action.dismiss_fire"); },
  get allow() { return t("inbox.action.allow"); },
  get lower() { return t("inbox.action.lower"); },
  get allow_continue() { return t("inbox.action.allow_continue"); },
};

function _clipInboxText(text, maxLen = 120) {
  const s = String(text || "").replace(/\s+/g, " ").trim();
  if (!s) return "";
  return s.length > maxLen ? `${s.slice(0, maxLen)}…` : s;
}

function _inboxPosInt(v) {
  const n = Number(v);
  return Number.isInteger(n) && n > 0 ? n : null;
}

function _inboxNonNegInt(v) {
  const n = Number(v);
  return Number.isInteger(n) && n >= 0 ? n : null;
}

function _inboxActionLabel(kind, actionId) {
  if (kind === "awaiting_approval" && actionId === "open_run") return t("inbox.action.viewTaskList");
  if (kind === "agent_quota" && actionId === "open_task") return t("inbox.action.reassignOrOpen");
  if (kind === "node_offline" && actionId === "open_task") return t("inbox.action.viewTask");
  return INBOX_ACTION_LABELS[actionId] || actionId || t("inbox.action.fallback");
}

function isInboxItemDismissible(item) {
  return Boolean(
    item &&
    item.dismissible === true &&
    String(item.kind || "").trim() === "brain_message" &&
    String(item.message_id || "").trim()
  );
}

function _inboxDismissPath(item) {
  const actions = Array.isArray(item?.actions) ? item.actions : [];
  const dismissAct = actions.find((a) => a && typeof a === "object" && String(a.id) === "dismiss" && a.path);
  if (dismissAct) return String(dismissAct.path);
  const messageId = String(item?.message_id || "").trim();
  return messageId ? `/api/live/inbox/brain-messages/${encodeURIComponent(messageId)}/read` : "";
}

const _inboxDismissInFlight = new Set();

/**
 * Pure formatter turning a Broker `/api/live/inbox` item into { title, desc, actions }.
 * Strictly follows P1 and §4.3: values come only from real backend fields; missing fields are omitted.
 */
function formatInboxItem(item, ctx = {}) {
  const it = item && typeof item === "object" ? item : {};
  const kind = String(it.kind || "").trim();
  const nowDate = ctx?.now instanceof Date ? ctx.now : ctx?.now != null ? new Date(ctx.now) : new Date();
  const taskTitle = String(it.task_title || "").trim();
  const runTitle = String(it.run_title || "").trim();
  const agentId = String(it.agent_id || "").trim();
  const brainId = String(it.brain_id || "").trim();
  const attemptNo = _inboxPosInt(it.attempt_no);
  const taskCount = _inboxPosInt(it.task_count);
  const escReasons = Array.isArray(it.escalation_reasons)
    ? it.escalation_reasons.map((r) => String(r || "").trim()).filter(Boolean)
    : [];
  const reason = it.reason && typeof it.reason === "object" ? it.reason : {};

  let title = "";
  let desc = "";

  const listSep = t("common.listSep");
  const semiSep = t("common.semicolonSep");

  if (kind === "review") {
    title = taskTitle ? t("inbox.review.title", { task: taskTitle }) : t("inbox.review.titleFallback");
    desc = [
      agentId ? t("inbox.review.agentDone", { agent: agentId }) : "",
      runTitle ? t("inbox.runPrefix", { run: runTitle }) : "",
      scopeOutsideText(it.scope_outside?.count, it.scope_outside?.files),
      escReasons.length ? escReasons.join(semiSep) : "",
    ].filter(Boolean).join(" · ");
  } else if (kind === "needs_decision") {
    title = taskTitle ? t("inbox.needsDecision.title", { task: taskTitle }) : t("inbox.needsDecision.titleFallback");
    const blockers = Array.isArray(reason.blockers)
      ? reason.blockers.map((b) => String(b || "").trim()).filter(Boolean)
      : [];
    const why =
      escReasons.join(semiSep) ||
      blockers.join(semiSep) ||
      _clipInboxText(reason.summary, 120) ||
      _clipInboxText(reason.executor_summary, 120);
    desc = why || (runTitle ? t("inbox.runPrefix", { run: runTitle }) : "");
  } else if (kind === "merge_conflict") {
    title = taskTitle ? t("inbox.mergeConflict.title", { task: taskTitle }) : t("inbox.mergeConflict.titleFallback");
    const files = Array.isArray(reason.conflict_files)
      ? reason.conflict_files.map((f) => String(f || "").trim()).filter(Boolean)
      : [];
    const failedChecks = Array.isArray(reason.failed_checks)
      ? reason.failed_checks.map((c) => String(c || "").trim()).filter(Boolean)
      : [];
    if (files.length) {
      const shown = files.length <= 3
        ? files.join(listSep)
        : t("inbox.mergeConflict.filesMany", { files: files.slice(0, 3).join(listSep), count: files.length });
      desc = t("inbox.mergeConflict.files", { files: shown });
    } else if (failedChecks.length) {
      desc = t("inbox.mergeConflict.failedChecks", { checks: failedChecks.join(listSep) });
    } else {
      desc = t("inbox.mergeConflict.fallback");
    }
  } else if (kind === "awaiting_approval") {
    const isPlanGrowth = String(reason.kind || "").trim() === "plan_growth";
    const planned = _inboxNonNegInt(reason.planned);
    const added = _inboxNonNegInt(reason.added);
    const waiting = _inboxNonNegInt(reason.waiting);
    if (isPlanGrowth) {
      title = t("inbox.awaitingApproval.planGrowthTitle");
      const growthText = planned !== null && added !== null && waiting !== null
        ? t("inbox.awaitingApproval.planGrowthReason", { planned, added, waiting })
        : "";
      desc = [
        runTitle ? t("inbox.runQuoted", { run: runTitle }) : "",
        growthText || (taskCount !== null ? t("inbox.awaitingApproval.count", { count: taskCount }) : ""),
      ].filter(Boolean).join(" · ");
    } else {
      title = t("inbox.awaitingApproval.title");
      desc = [
        runTitle ? t("inbox.runQuoted", { run: runTitle }) : "",
        taskCount !== null ? t("inbox.awaitingApproval.count", { count: taskCount }) : "",
      ].filter(Boolean).join(" · ");
    }
  } else if (kind === "brain_message") {
    title = t("inbox.brainMessage.title");
    const body = _clipInboxText(it.text, 120);
    desc = brainId && body ? t("inbox.brainMessage.withSender", { brain: brainId, body }) : body || brainId;
  } else if (kind === "failed_exhausted") {
    title = taskTitle ? t("inbox.failedExhausted.title", { task: taskTitle }) : t("inbox.failedExhausted.titleFallback");
    const why = _clipInboxText(reason.summary, 100);
    desc = [
      attemptNo !== null ? t("inbox.failedExhausted.retries", { count: attemptNo }) : "",
      why,
    ].filter(Boolean).join(" · ");
  } else if (kind === "run_paused") {
    const pauseKind = String(it.pause_kind || "").trim();
    title = pauseKind === "circuit_open"
      ? t("inbox.runPaused.circuit")
      : pauseKind === "environment"
      ? t("inbox.runPaused.env")
      : t("inbox.runPaused.generic");
    const pausedReason = _clipInboxText(runPauseReasonText(it.paused_reason), 120);
    desc = [
      runTitle ? t("inbox.runQuoted", { run: runTitle }) : "",
      pausedReason,
    ].filter(Boolean).join(" · ");
  } else if (kind === "executor_paused") {
    title = t("inbox.executorPaused.title", { agent: agentId, reason: it.paused_reason || "" });
    desc = String(it.node_id || "");
  } else if (kind === "agent_quota") {
    title = agentId ? t(it.balance ? "inbox.agentQuota.noBalance" : "inbox.agentQuota.title", { agent: agentId }) : t("inbox.agentQuota.titleFallback");
    const resetLabel = it.resets_at && typeof formatWaitingLocalTime === "function"
      ? formatWaitingLocalTime(it.resets_at, nowDate)
      : "";
    desc = [
      taskCount !== null ? t("inbox.queuedWaitingCount", { count: taskCount }) : "",
      resetLabel ? t("inbox.resetsAt", { time: resetLabel }) : "",
    ].filter(Boolean).join(" · ");
  } else if (kind === "node_offline") {
    const nodeIds = Array.isArray(it.node_ids)
      ? it.node_ids.map((n) => String(n || "").trim()).filter(Boolean)
      : [];
    title = nodeIds.length ? t("inbox.nodeOffline.title", { nodes: nodeIds.join(listSep) }) : t("inbox.nodeOffline.titleFallback");
    desc = [
      agentId ? t("inbox.nodeOffline.agentOffline", { agent: agentId }) : "",
      taskCount !== null ? t("inbox.queuedWaitingCount", { count: taskCount }) : "",
    ].filter(Boolean).join(" · ");
  } else if (kind === "task_stalled") {
    title = taskTitle ? t("inbox.taskStalled.title", { task: taskTitle }) : t("inbox.taskStalled.titleFallback");
    const idleSec = it.idle_sec !== null && it.idle_sec !== undefined && it.idle_sec !== "" ? Number(it.idle_sec) : NaN;
    const idleMins = Number.isFinite(idleSec) && idleSec >= 0 ? Math.floor(idleSec / 60) : null;
    const lastAction = _clipInboxText(it.last_action, 80);
    desc = [
      agentId,
      idleMins !== null ? t("inbox.taskStalled.idleMins", { mins: idleMins }) : "",
      lastAction,
    ].filter(Boolean).join(" · ");
  } else if (kind === "pr_failed") {
    // F45: the Broker's reason is a short English line; the outcome says it in plain words.
    title = t("chat.card.prFailed");
    desc = [runTitle ? t("inbox.runQuoted", { run: runTitle }) : "", prOutcomeText(String(reason.outcome || ""))]
      .filter(Boolean).join(" · ");
  } else if (kind === "timer_rule_disabled") {
    // F49: the rule stopped at its failure limit; switching it on is the operator's.
    title = t("inbox.timerDisabled.title", { name: String(it.rule_name || "") });
    desc = _inboxPosInt(reason.failures) ? t("inbox.timerDisabled.desc", { count: reason.failures }) : "";
  } else if (kind === "timer_rule_blocked") {
    title = t("inbox.timerBlocked.title", { name: String(it.rule_name || "") });
    desc = [t(`timer.outcome.${String(reason.code || "error")}`), _clipInboxText(reason.summary, 120)].filter(Boolean).join(" · ");
  } else if (kind === "memory_suggestion") {
    // F76: only the operator writes preferences; a Brain's note is shown as it wrote it.
    title = t("inbox.memorySuggestion.title");
    desc = _clipInboxText(it.text, 200);
  } else if (kind === "permission") {
    // A queued task that asks for more than its agent may do, or than its machine can hold.
    title = t("inbox.permission.title", { task: taskTitle });
    const gaps = (Array.isArray(reason.gaps) ? reason.gaps : []).map((gap) =>
      t(`inbox.permission.gap.${gap === "write" && reason.level === "read" ? "change" : gap}`));
    const level = t(`inbox.permission.level.${reason.level}`);
    desc = [
      reason.reason === "above_ceiling"
        ? t("inbox.permission.aboveCeiling", { agent: agentId, level, ceiling: t(`inbox.permission.level.${reason.ceiling}`) })
        : reason.reason === "not_supported" ? t("inbox.permission.notSupported", { agent: agentId, level }) : "",
      gaps.length ? t("inbox.permission.gaps", { agent: agentId, gaps: gaps.join(listSep) }) : "",
    ].filter(Boolean).join(" · ");
  } else if (kind === "brain_stalled") {
    title = typeof formatBrainStalledStatus === "function"
      ? formatBrainStalledStatus(it, { now: nowDate })
      : t("brainStalled.idleFallback");
    desc = runTitle ? t("inbox.runQuoted", { run: runTitle }) : "";
  } else {
    title = taskTitle || runTitle || t("inbox.genericTitle");
    desc = _clipInboxText(it.text || reason.summary || it.paused_reason, 120);
  }

  const dismissible = isInboxItemDismissible(it);
  let sourceActions = Array.isArray(it.actions) ? it.actions : [];
  if (!sourceActions.length && it.action && typeof it.action === "object" && String(it.action.kind || "") === "wake_brain") {
    const wakeBrainId = String(it.action.brain_id || brainId || "").trim();
    if (wakeBrainId) {
      sourceActions = [{
        id: "wake_brain",
        method: "POST",
        path: `/api/live/brains/${encodeURIComponent(wakeBrainId)}/wake`,
      }];
    }
  }
  const rawActions = sourceActions
    .filter((a) => a && typeof a === "object" && a.id && !(dismissible && String(a.id) === "dismiss"))
    .slice(0, 2);
  const actions = rawActions
    .map((a, idx) => ({
      id: String(a.id),
      label: it.explore && String(a.id) === "accept" ? t("explore.btnAccept") : _inboxActionLabel(kind, String(a.id)),
      primary: idx === 0,
      method: String(a.method || "GET").toUpperCase(),
      path: String(a.path || ""),
      body: a.body && typeof a.body === "object" ? a.body : null,
      query: a.query && typeof a.query === "object" ? a.query : null,
      input: a.input ? String(a.input) : null,
    }));

  return { title, desc, actions, dismissible };
}

async function refreshLiveInbox(projectId) {
  const seq = ++appState.live.inboxRefresh;
  if (!appState.live.connected || !projectId) {
    appState.live.inbox = { projectId: null, items: [], total: 0, loaded: false, error: null };
    return null;
  }
  try {
    const data = await apiFetch(`/api/live/inbox?project_id=${encodeURIComponent(projectId)}`, {
      cache: "no-store",
    });
    if (seq !== appState.live.inboxRefresh) return null;
    const items = Array.isArray(data?.items) ? data.items : [];
    const total = Number.isInteger(Number(data?.total)) ? Number(data.total) : items.length;
    appState.live.inbox = {
      projectId: data?.project_id || projectId,
      items,
      total,
      loaded: true,
      error: null,
    };
    return appState.live.inbox;
  } catch (err) {
    if (seq !== appState.live.inboxRefresh) return null;
    appState.live.inbox = {
      projectId,
      items: [],
      total: 0,
      loaded: true,
      error: err?.message || t("inbox.loadFailed"),
    };
    return null;
  }
}

async function dismissInboxItem(item) {
  if (!isInboxItemDismissible(item)) return null;
  const messageId = String(item.message_id || "").trim();
  const path = _inboxDismissPath(item);
  if (!messageId || !path) return null;
  if (_inboxDismissInFlight.has(messageId)) return null;
  _inboxDismissInFlight.add(messageId);

  const inbox = appState.live.inbox;
  const prevItems = Array.isArray(inbox?.items) ? inbox.items : [];
  const matchItem = (it) =>
    it === item || (it && it.kind === "brain_message" && String(it.message_id || "").trim() === messageId);
  const removedIdx = prevItems.findIndex(matchItem);
  const removedItem = removedIdx >= 0 ? prevItems[removedIdx] : item;

  if (inbox && removedIdx >= 0) {
    const nextItems = prevItems.filter((_, i) => i !== removedIdx);
    const prevTotal = Number(inbox.total);
    inbox.items = nextItems;
    inbox.total = Math.max(0, Number.isInteger(prevTotal) ? prevTotal - 1 : nextItems.length);
    renderTopbarInboxBadge();
    renderInboxPane();
  }

  try {
    const res = await apiFetch(path, { method: "POST" });
    const pid = appState.live.inbox?.projectId || appState.live.projectId;
    if (pid && typeof refreshLiveInbox === "function") {
      await refreshLiveInbox(pid);
      renderTopbarInboxBadge();
      renderInboxPane();
    }
    return res ?? { ok: true, message_id: messageId };
  } catch (err) {
    const curInbox = appState.live.inbox;
    if (curInbox && Array.isArray(curInbox.items) && removedIdx >= 0) {
      if (!curInbox.items.some(matchItem)) {
        const insertAt = Math.min(Math.max(0, removedIdx), curInbox.items.length);
        const restored = curInbox.items.slice();
        restored.splice(insertAt, 0, removedItem);
        curInbox.items = restored;
        const curTotal = Number(curInbox.total);
        curInbox.total = Math.max(restored.length, Number.isInteger(curTotal) ? curTotal + 1 : restored.length);
      }
      renderTopbarInboxBadge();
      renderInboxPane();
    }
    if (typeof showToast === "function") {
      showToast(t("inbox.toastDismissFailed", { message: err?.message || String(err || "") }), "error");
    }
    return null;
  } finally {
    _inboxDismissInFlight.delete(messageId);
  }
}

async function executeInboxAction(item, action) {
  if (!item || !action) return null;
  const aid = String(action.id || "");

  if (aid === "dismiss" && isInboxItemDismissible(item)) {
    return dismissInboxItem(item);
  }

  if (aid === "accept" && item.task_id && typeof runLiveTaskAction === "function") {
    return runLiveTaskAction(item.task_id, "accept");
  }
  if (aid === "view_diff" && item.run_id && item.task_id && typeof openTaskDrawer === "function") {
    openTaskDrawer(item.run_id, item.task_id, { openDiff: true });
    return { opened: "diff" };
  }
  if (aid === "open_task" && item.run_id && item.task_id && typeof openTaskDrawer === "function") {
    openTaskDrawer(item.run_id, item.task_id);
    return { opened: "task" };
  }
  if (aid === "redo" && item.task_id && typeof runLiveTaskAction === "function") {
    return runLiveTaskAction(item.task_id, "reject");
  }
  if (aid === "approve" && item.run_id && typeof approveLiveRunDag === "function") {
    return approveLiveRunDag(item.run_id);
  }
  if (aid === "open_run" && item.run_id) {
    if (typeof focusRunInRunMode === "function") focusRunInRunMode(item.run_id);
    else {
      appState.focusedRunId = item.run_id;
      if (typeof renderAll === "function") renderAll({ forceInspector: true });
    }
    return { opened: "run" };
  }
  if (aid === "reply" && item.conversation_id && typeof focusChatConversation === "function") {
    focusChatConversation(item.conversation_id);
    return { opened: "conversation" };
  }
  if (aid === "reply" && item.brain_id && typeof openBrainChat === "function") {
    openBrainChat({
      brainId: item.brain_id,
      projectId: appState.live.projectId,
      runId: item.run_id || null,
      runTitle: item.run_title || "",
    });
    return { opened: "brain_chat" };
  }
  if (aid === "retry" && item.task_id && typeof runLiveTaskAction === "function") {
    return runLiveTaskAction(item.task_id, "retry");
  }
  if (aid === "drop" && item.task_id && typeof runLiveTaskAction === "function") {
    return runLiveTaskAction(item.task_id, "drop");
  }
  if (aid === "resume" && item.run_id && typeof resumeLiveCircuit === "function") {
    return resumeLiveCircuit(item.run_id);
  }
  if (aid === "open_nodes" && typeof openNodeHub === "function") {
    const nodeId = Array.isArray(item.node_ids) && item.node_ids.length ? item.node_ids[0] : null;
    await openNodeHub("executors", { nodeId, agentId: item.agent_id || "" });
    return { opened: "nodes" };
  }
  if (aid === "wake_brain") {
    const bid = String(item.brain_id || item.action?.brain_id || "").trim();
    if (typeof wakeLiveBrain === "function") {
      return wakeLiveBrain(bid, { path: action.path || "" });
    }
  }
  if (aid === "refresh_account" && action.path) {
    try {
      await apiFetch(action.path, { method: action.method || "POST" });
      if (typeof showToast === "function") showToast(t("inbox.toastQuotaRefreshed", { agent: item.agent_id || "Agent" }), "success");
      if (typeof refreshLiveSnapshot === "function") await refreshLiveSnapshot({ silent: true });
      return { ok: true };
    } catch (err) {
      if (typeof showToast === "function") showToast(t("inbox.toastQuotaRefreshFailed", { message: err.message }), "error");
      return null;
    }
  }

  if ((aid === "promote_note" || aid === "keep_note") && action.path) {
    try {
      await apiFetch(action.path, { method: "POST", body: "{}" });
      if (typeof showToast === "function") showToast(t(aid === "promote_note" ? "memory.promoted" : "memory.kept"), "success");
      if (typeof refreshOpenMemory === "function") refreshOpenMemory();
      if (typeof refreshLiveSnapshot === "function") await refreshLiveSnapshot({ silent: true });
      return { ok: true };
    } catch (err) {
      if (typeof showToast === "function") showToast(t("inbox.toastActionFailed", { message: err.message }), "error");
      return null;
    }
  }

  // Generic fallback for any Broker-advertised action path
  if (action.path) {
    const method = String(action.method || "POST").toUpperCase();
    const opts = { method };
    if (method !== "GET" && method !== "HEAD") {
      const payload = action.body ? { ...action.body } : {};
      if (action.input) {
        const val = prompt(t("inbox.promptInput"), "");
        if (val === null) return null;
        const trimmed = val.trim();
        if (!trimmed) {
          if (typeof showToast === "function") showToast(t("inbox.toastInputRequired"), "warn");
          return null;
        }
        payload[action.input] = trimmed;
      }
      opts.body = JSON.stringify(payload);
    }
    try {
      const res = await apiFetch(action.path, opts);
      if (typeof refreshLiveSnapshot === "function") await refreshLiveSnapshot({ silent: true });
      return res;
    } catch (err) {
      if (typeof showToast === "function") showToast(t("inbox.toastActionFailed", { message: err.message }), "error");
      return null;
    }
  }
  return null;
}

function renderTopbarInboxBadge() {
  const btn = typeof document !== "undefined" ? document.getElementById("btn-topbar-inbox") : null;
  const label = typeof document !== "undefined" ? document.getElementById("topbar-inbox-label") : null;
  if (!btn || !label) return;
  const connected = Boolean(appState.live.connected);
  const total = connected ? Math.max(0, Number(appState.live.inbox?.total) || 0) : 0;
  label.textContent = t("topbar.inboxLabel", { count: total });
  btn.classList.toggle("hidden", total <= 0);
  btn.setAttribute("aria-label", t("topbar.inboxAria", { count: total }));
  btn.title = total > 0 ? t("topbar.inboxTitleHasItems", { count: total }) : t("topbar.inboxTitleEmpty");
}

function navigateToInbox() {
  if (typeof setStudioMode === "function" && appState.studioMode !== "run") {
    setStudioMode("run");
  }
  // Phones have one column: the inbox takes it until its back button or an opened conversation (F51).
  if (typeof isPhoneLayout === "function" && isPhoneLayout()) {
    document.getElementById("run-workspace")?.classList.add("inbox-open");
    if (typeof syncPhoneHistory === "function") syncPhoneHistory();
  }
  const pane = typeof document !== "undefined" ? document.getElementById("run-inbox-pane") : null;
  if (pane) {
    pane.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
    pane.classList.add("is-highlighted");
    setTimeout(() => pane.classList.remove("is-highlighted"), 900);
  }
}

function closeInboxView() {
  if (typeof document !== "undefined") document.getElementById("run-workspace")?.classList.remove("inbox-open");
  if (typeof syncPhoneHistory === "function") syncPhoneHistory();
}

function renderInboxPane() {
  const bodyEl = typeof document !== "undefined" ? document.getElementById("run-inbox-body") : null;
  const countEl = typeof document !== "undefined" ? document.getElementById("run-inbox-count") : null;
  if (!bodyEl) return;

  const inbox = appState.live.inbox || { items: [], total: 0, loaded: false, error: null };
  const items = Array.isArray(inbox.items) ? inbox.items : [];
  const total = appState.live.connected ? Math.max(0, Number(inbox.total) || 0) : 0;

  const workspaceEl = typeof document !== "undefined" ? document.getElementById("run-workspace") : null;
  if (countEl) {
    countEl.textContent = String(total);
    countEl.classList.toggle("hidden", total <= 0);
  }
  const shouldCollapse = !inbox.error && items.length === 0;
  workspaceEl?.classList.toggle("inbox-collapsed", shouldCollapse);

  if (!appState.live.connected) {
    bodyEl.innerHTML = `<div class="inbox-empty muted text-xs">${esc(t("inbox.emptyOffline"))}</div>`;
    return;
  }
  if (!appState.live.projectId || !appState.live.projectRegistered) {
    bodyEl.innerHTML = `<div class="inbox-empty muted text-xs">${esc(t("inbox.emptyNoProject"))}</div>`;
    return;
  }
  if (inbox.error) {
    bodyEl.innerHTML = `<div class="inbox-error text-xs" role="alert">${esc(t("inbox.readFailed", { error: inbox.error }))}</div>`;
    return;
  }
  if (items.length === 0) {
    bodyEl.innerHTML = `<div class="inbox-empty">${esc(t("inbox.emptyAllClear"))}</div>`;
    return;
  }

  const formatted = items.map((item) => ({ item, view: formatInboxItem(item) }));
  bodyEl.innerHTML = formatted
    .map(({ item, view }, itemIdx) => {
      const subjectId = String(item.agent_id || item.brain_id || "").trim();
      const subjectIcon = subjectId && typeof agentIconForAgent === "function" ? agentIconForAgent(subjectId) : "";
      return `
      <article class="inbox-card" data-inbox-kind="${esc(item.kind || "")}" data-inbox-index="${itemIdx}">
        <div class="inbox-card-head">
          <span class="inbox-card-dot" aria-hidden="true"></span>
          <div class="inbox-card-title">${subjectIcon}${esc(view.title)}${explorePillHtml(item)}</div>
          ${
            view.dismissible
              ? `<button type="button" class="inbox-card-dismiss" data-inbox-dismiss="${itemIdx}" data-message-id="${esc(item.message_id || "")}" aria-label="${esc(t("inbox.dismissAria"))}" title="${esc(t("inbox.dismissTitle"))}">×</button>`
              : ""
          }
        </div>
        ${view.desc ? `<div class="inbox-card-desc">${esc(view.desc)}</div>` : ""}
        ${
          view.actions.length
            ? `<div class="inbox-card-actions">${view.actions
                .map(
                  (act, actIdx) =>
                    `<button type="button" class="btn btn-xs ${act.primary ? "btn-inbox-primary" : "btn-secondary"}" data-inbox-item="${itemIdx}" data-inbox-action="${actIdx}" data-action-id="${esc(act.id)}">${esc(act.label)}</button>`
                )
                .join("")}</div>`
            : ""
        }
      </article>
    `;
    })
    .join("");

  bodyEl.querySelectorAll("[data-inbox-item][data-inbox-action]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const i = Number(btn.dataset.inboxItem);
      const a = Number(btn.dataset.inboxAction);
      const entry = formatted[i];
      const act = entry?.view?.actions?.[a];
      if (!entry || !act) return;
      btn.disabled = true;
      try {
        await executeInboxAction(entry.item, act);
      } finally {
        btn.disabled = false;
      }
    });
  });

  bodyEl.querySelectorAll("[data-inbox-dismiss]").forEach((btn) => {
    btn.addEventListener("click", async (e) => {
      e?.stopPropagation?.();
      const i = Number(btn.dataset.inboxDismiss);
      const entry = formatted[i];
      if (!entry || !entry.view?.dismissible) return;
      btn.disabled = true;
      try {
        await dismissInboxItem(entry.item);
      } finally {
        btn.disabled = false;
      }
    });
  });
}
