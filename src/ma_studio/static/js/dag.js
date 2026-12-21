/* Topology Studio · Task DAG drawer and task session. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Bottom Cross-Agent Swimlane DAG Drawer ---------------- */

function computeDagLayers(tasks) {
  const byId = new Map(tasks.map((t) => [t.id, t]));
  const memo = new Map();
  const visit = (id, stack = new Set()) => {
    if (memo.has(id)) return memo.get(id);
    if (stack.has(id)) return 0;
    stack.add(id);
    const t = byId.get(id);
    const deps = (t?.depends_on || []).filter((d) => byId.has(d));
    const layer = deps.length === 0 ? 0 : Math.max(...deps.map((d) => visit(d, stack))) + 1;
    memo.set(id, layer);
    return layer;
  };
  tasks.forEach((t) => visit(t.id));
  return memo;
}

function renderTaskSessionDrawer(titleEl, ctrlEl, bodyEl, invMap) {
  const ref = getActiveSessionTaskRef();
  const found = ref ? findRunAndTask(ref.runId, ref.taskId) : null;
  if (!found || !found.task) {
    titleEl.innerHTML = `<span class="muted">${esc(t("dag.sessionEmptyHint"))}</span>`;
    ctrlEl.innerHTML = "";
    bodyEl.innerHTML = `
      <div class="info-card" style="margin:6px 0">
        <div style="font-weight:700;font-size:12px;margin-bottom:4px">${esc(t("dag.sessionEmptyTitle"))}</div>
        <div class="muted text-xs" style="line-height:1.6">
          ${esc(t("dag.sessionEmptyDesc"))}
        </div>
      </div>
    `;
    return;
  }

  const { run, task } = found;
  const rawStatus = task.raw_status || task.status;
  const meta = TASK_STATUS_META[task.status] || { icon: "•", label: task.status };
  const agentName = invMap.get(task.assignee_agent_id)?.name || task.target_agent || task.assignee_agent_id || t("run.unassigned");
  const check = rawStatus === "MERGE_VERIFYING"
    ? projectMergeChecks(appState.live.projectId)?.active.find((item) => item.task_id === task.id && item.run_id === run.id)
    : null;

  const cached = appState.live.selectedTaskDetail?.taskId === task.id ? appState.live.selectedTaskDetail : null;
  const detail = cached?.data || null;
  const taskWaiting = detail?.task?.waiting !== undefined ? detail.task.waiting : task.waiting;
  const waitingText = typeof formatTaskWaitingText === "function" ? formatTaskWaitingText(task, taskWaiting) : "";

  titleEl.innerHTML = `
    <span class="run-color-dot" style="background:${esc(run.color)}"></span>
    <span>${meta.icon} ${esc(task.code)} · ${esc(task.title)}</span>
    ${explorePillHtml(task)}
    ${task.explore && rawStatus === "ACCEPTED" ? `<span class="pill" title="${esc(rawStatus)}">${esc(t("explore.phase"))}</span>` : statusPill(rawStatus)}
    ${waitingText ? `<span class="pill pill-waiting" title="${esc(waitingText)}">${esc(waitingText)}</span>` : ""}
    ${
      task.needs_operator
        ? `<span class="pill pill-needs-operator" title="${esc((task.escalation_reasons || []).join("\n"))}">${esc(t("dag.needsOperatorPill"))}</span>`
        : ""
    }
    <span class="pill">Agent: ${(task.target_agent || task.assignee_agent_id) && typeof agentIconForAgent === "function" ? agentIconForAgent(invMap.get(task.assignee_agent_id) || task.target_agent || task.assignee_agent_id) : ""}${esc(task.target_agent || agentName)}</span>
    ${task.attempt_no ? `<span class="pill">${esc(t("dag.attemptPill", { n: task.attempt_no }))}</span>` : ""}
    ${rawStatus === "MERGE_VERIFYING" ? `<span class="pill">${esc(t("dag.mergeCheckPill", { status: mergeCheckStatus(check), node: check?.node_id || t("common.unknown") }))}</span>` : ""}
  `;

  const canRetry = LIVE_RETRY_STATUSES.includes(rawStatus);
  const canReview = LIVE_REVIEW_STATUSES.includes(rawStatus);
  const canDrop = !["ACCEPTED", "DROPPED", "CANCELLED"].includes(rawStatus);
  const canContinue = !["LEASED", "RUNNING"].includes(rawStatus);
  const isAccepted = rawStatus === "ACCEPTED" || task.status === "ACCEPTED";

  ctrlEl.innerHTML = `
    <button id="btn-session-refresh" class="btn btn-secondary btn-xs">${esc(t("dag.btnRefresh"))}</button>
    ${canReview ? `<button id="btn-session-accept" class="btn btn-primary btn-xs">${esc(t(task.explore ? "explore.btnAccept" : "dag.btnAccept"))}</button>` : ""}
    ${canRetry ? `<button id="btn-session-retry" class="btn btn-secondary btn-xs" title="${esc(t("dag.btnRetryTitle"))}">${esc(t("dag.btnRetry"))}</button>` : ""}
    ${canDrop ? `<button id="btn-session-drop" class="btn btn-danger btn-xs" title="${esc(t("dag.btnDropTitle"))}">${esc(t("dag.btnDrop"))}</button>` : ""}
  `;

  document.getElementById("btn-session-refresh")?.addEventListener("click", () => {
    loadLiveTaskDetail(task.id, `${task.id}:manual:${Date.now()}`, { force: true });
  });
  document.getElementById("btn-session-accept")?.addEventListener("click", () => {
    runLiveTaskAction(task.id, "accept", { skipPrompt: true });
  });
  document.getElementById("btn-session-retry")?.addEventListener("click", () => {
    const verifyBox = document.getElementById("session-verify-patch-box");
    const cachedDetail = appState.live.selectedTaskDetail?.taskId === task.id ? appState.live.selectedTaskDetail?.data : null;
    const baseVer = cachedDetail?.task?.spec?.verification || { commands: [], require_clean_git_diff: false };
    // B163: this button says "from scratch", so it asks for that: a new session at the task's base commit.
    const extra = { next_target_agent: task.target_agent, from_base: true };
    const matchingBox = verifyBox && (!verifyBox.dataset.taskId || verifyBox.dataset.taskId === task.id) ? verifyBox : null;
    if (matchingBox && matchingBox.dataset.dirty === "true") {
      const { specPatch, error } = buildVerificationSpecPatch(matchingBox.querySelector("[data-verify-cmd-list]"), baseVer);
      const errEl = matchingBox.querySelector(".verify-patch-error");
      if (errEl) errEl.textContent = error || "";
      if (error) {
        matchingBox.open = true;
        if (typeof showToast === "function") showToast(error, "warn");
        return;
      }
      if (specPatch) extra.spec_patch = specPatch;
    } else {
      const inheritedError = validateVerificationCommandsList(baseVer.commands);
      if (inheritedError) {
        if (matchingBox) {
          const errEl = matchingBox.querySelector(".verify-patch-error");
          if (errEl) errEl.textContent = inheritedError;
          matchingBox.open = true;
        }
        if (typeof showToast === "function") showToast(inheritedError, "warn");
        return;
      }
    }
    runLiveTaskAction(task.id, "retry", extra);
  });
  document.getElementById("btn-session-drop")?.addEventListener("click", () => {
    runLiveTaskAction(task.id, "drop");
  });

  // Preserve inline reply draft, dirty verification editor & scroll position across live refreshes
  const existingInput = document.getElementById("inp-session-followup");
  const prevDraft = existingInput ? existingInput.value : "";
  const prevFocused = existingInput && document.activeElement === existingInput;
  const existingSessionVerifyBox = bodyEl.querySelector("#session-verify-patch-box");
  const prevSessionVerifyBox =
    existingSessionVerifyBox?.dataset.taskId === task.id && existingSessionVerifyBox.dataset.dirty === "true"
      ? existingSessionVerifyBox
      : null;
  const prevStream = bodyEl.querySelector(".session-stream");
  const wasAtBottom = prevStream
    ? prevStream.scrollHeight - prevStream.scrollTop - prevStream.clientHeight < 40
    : true;


  // Trigger Live detail fetch if we don't have data for this taskId yet
  if (!cached && appState.live.loadingTaskKey !== task.id) {
    loadLiveTaskDetail(task.id, "init");
  }

  const needsOperator = Boolean(detail?.task?.needs_operator ?? task.needs_operator);
  const escalationReasons = detail?.task?.escalation_reasons ?? task.escalation_reasons ?? [];
  const langKey = typeof getLang === "function" ? getLang() : "zh";
  const sessionSig = `${langKey}|${task.id}|${rawStatus}|${task.attempt_no || 0}|${needsOperator ? 1 : 0}|${escalationReasons.join(";")}|${waitingText}|${cached?.fp || (cached?.error ? "err" : "loading")}`;
  if (bodyEl.dataset.sessionRenderSig === sessionSig) {
    return;
  }

  if (!detail) {
    bodyEl.dataset.sessionRenderSig = sessionSig;
    bodyEl.innerHTML = `<div class="muted text-xs" style="padding:12px">${
      cached?.error ? esc(t("dag.loadFailed", { error: cached.error })) : esc(t("dag.loading"))
    }</div>`;
    return;
  }

  // Snapshot currently expanded <details> blocks and scroll positions so live updates never snap them shut
  const openDetailKeys = new Set();
  bodyEl.querySelectorAll("details[data-dkey]").forEach((d) => {
    if (d.open) openDetailKeys.add(d.dataset.dkey);
  });
  const hadPreviousStream = Boolean(prevStream && bodyEl.dataset.sessionTaskId === task.id);
  const prevScrollTop = prevStream ? prevStream.scrollTop : 0;
  bodyEl.dataset.sessionRenderSig = sessionSig;
  bodyEl.dataset.sessionTaskId = task.id;

  const spec = detail.task?.spec || {};
  const obj = spec.objective || {};
  const attempts = (detail.attempts || []).slice().sort((a, b) => (a.attempt_no || 0) - (b.attempt_no || 0));
  const events = detail.events || [];
  const logs = detail.logs || [];

  const promptLog = logs.find((l) => l.filename === "prompt.md");
  const prevFeedback = spec.context_pack?.previous_attempt_feedback || "";

  const rawObjSummary = String(obj.summary || task.title || "");
  const topoSplitIdx = rawObjSummary.indexOf("\n\n## Canvas Topology");
  const cleanUserPrompt = (topoSplitIdx >= 0 ? rawObjSummary.slice(0, topoSplitIdx) : rawObjSummary).trim();
  const injectedTopoBlock = topoSplitIdx >= 0 ? rawObjSummary.slice(topoSplitIdx).trim() : "";

  const promptBubbleHtml = `
    <div class="session-bubble session-bubble-user">
      <div class="session-bubble-head">
        <span>${esc(t("dag.promptDispatchedTo", { agent: task.target_agent || agentName }))}</span>
        <span class="muted">${esc(spec.task_type || "TASK")} · ${esc(spec.sandbox_mode || "")} · ${esc((detail.task?.created_at || "").slice(11, 19))}</span>
      </div>
      <div style="white-space:pre-wrap;word-break:break-word">${esc(cleanUserPrompt || task.title)}</div>
      ${
        (obj.acceptance_criteria || []).length
          ? `<div class="text-xs muted" style="margin-top:6px"><strong>${esc(t("dag.acceptanceCriteria"))}</strong>${obj.acceptance_criteria.map((c) => `• ${esc(c)}`).join(" ")}</div>`
          : ""
      }
      ${
        prevFeedback
          ? `<div class="text-xs" style="margin-top:6px;padding:5px 8px;border-radius:5px;background:var(--warn-bg);border:1px solid var(--warn-line);color:var(--warn-ink)"><strong>${esc(t("dag.prevFeedback"))}</strong>${esc(prevFeedback)}</div>`
          : ""
      }
      ${
        injectedTopoBlock
          ? `<details data-dkey="topo:${task.id}" ${openDetailKeys.has(`topo:${task.id}`) ? "open" : ""} style="margin-top:6px"><summary class="text-xs muted" style="cursor:pointer">${esc(t("dag.viewInjectedTopo"))}</summary><pre class="session-pre">${esc(injectedTopoBlock)}</pre></details>`
          : ""
      }
      ${
        promptLog
          ? `<details data-dkey="prompt:${promptLog.artifact_id}" ${openDetailKeys.has(`prompt:${promptLog.artifact_id}`) ? "open" : ""} style="margin-top:4px"><summary class="text-xs muted" style="cursor:pointer">${esc(t("dag.viewFullPrompt", { n: promptLog.attempt_no }))}</summary><pre class="session-pre">${esc(promptLog.content)}</pre></details>`
          : ""
      }
    </div>
  `;

  // Distill noisy low-level step events into clean Code-Agent style conversation + tool chips
  const latestAttNo = Number(task.attempt_no || (attempts.length ? attempts[attempts.length - 1].attempt_no : 1));
  const currentAttEvents = events.filter((ev) => !ev.attempt_no || Number(ev.attempt_no) === latestAttNo);
  const toolCounts = new Map();
  const streamTextParts = [];
  const keyMilestones = [];
  for (const ev of currentAttEvents) {
    const et = String(ev.event_type || "");
    const msg = String(ev.summary || "").trim();
    if (!msg) continue;
    if (et === "task.progress") {
      if (msg === "AGY executing..." || msg.startsWith("[init]") || msg.includes("agent_response") || msg.endsWith("· ACTIVE")) {
        continue;
      }
      if (msg.startsWith("💬 ")) {
        streamTextParts.push(msg.slice(2).trim());
        continue;
      }
      if (msg.startsWith("[AGY] ")) {
        streamTextParts.push(msg.slice(6));
        continue;
      }
      const stepToolMatch = msg.match(/^\[step #\d+\]\s*(?:tool\(([^)]+)\)|([^\s·]+))\s*·\s*(DONE|ERROR|FAILED)/i);
      if (stepToolMatch) {
        const tName = stepToolMatch[1] || stepToolMatch[2] || "tool";
        const isErr = stepToolMatch[3].toUpperCase() !== "DONE";
        const k = isErr ? `❌ ${tName}` : tName;
        toolCounts.set(k, (toolCounts.get(k) || 0) + 1);
        continue;
      }
      const cleanToolMatch = msg.match(/^(🔧|❌)\s+(.+)$/);
      if (cleanToolMatch) {
        const k = cleanToolMatch[1] === "❌" ? `❌ ${cleanToolMatch[2]}` : cleanToolMatch[2];
        toolCounts.set(k, (toolCounts.get(k) || 0) + 1);
        continue;
      }
      if (msg.startsWith("✅ ") || msg.startsWith("Running Verification") || msg.startsWith("Local fast-fix") || msg.startsWith("Pushing branch")) {
        keyMilestones.push({ ts: (ev.occurred_at || "").slice(11, 19), text: msg });
      }
    } else if (["task.leased", "task.submitted", "task.needs_decision", "task.accepted", "task.rejected", "task.merge_conflict", "task.merge_verifying", "task.failed_exhausted", "task.failed_retryable"].includes(et)) {
      keyMilestones.push({ ts: (ev.occurred_at || "").slice(11, 19), text: msg });
    }
  }

  const toolChipsHtml = toolCounts.size
    ? `<div class="node-pills" style="margin-top:5px">${Array.from(toolCounts.entries())
        .map(([name, cnt]) => `<span class="pill">${name.startsWith("❌") ? esc(name) : `🔧 ${esc(name)}`}${cnt > 1 ? ` ×${cnt}` : ""}</span>`)
        .join("")}</div>`
    : "";

  const liveStreamText = streamTextParts.join("").trim();
  const hasLatestAttemptReport = attempts.some(
    (a) => Number(a.attempt_no) === latestAttNo && a.report && a.report.summary
  );

  const liveActivityHtml =
    rawStatus === "RUNNING" || (!hasLatestAttemptReport && (liveStreamText || toolCounts.size || keyMilestones.length))
      ? `
        <div class="session-bubble session-bubble-live">
          <div class="session-bubble-head">
            <span>${esc(rawStatus === "RUNNING" ? t("dag.liveRunning") : t("dag.liveKeyActions"))}${esc(t("dag.liveAttemptSuffix", { n: latestAttNo }))}</span>
            <span class="muted">${esc((events[events.length - 1]?.occurred_at || "").slice(11, 19))}</span>
          </div>
          ${
            liveStreamText
              ? `<div style="white-space:pre-wrap;word-break:break-word;margin-bottom:6px">${esc(liveStreamText)}</div>`
              : rawStatus === "RUNNING"
              ? `<div class="muted text-xs">${esc(t("dag.liveThinking"))}</div>`
              : ""
          }
          ${toolChipsHtml}
          ${
            keyMilestones.length
              ? `<div class="text-xs muted" style="margin-top:6px;line-height:1.5">${keyMilestones
                  .slice(-4)
                  .map((m) => `<div>• [${esc(m.ts)}] ${esc(m.text)}</div>`)
                  .join("")}</div>`
              : ""
          }
        </div>
      `
      : toolCounts.size
      ? `<div class="text-xs muted" style="padding:2px 4px;display:flex;align-items:center;gap:6px;flex-wrap:wrap"><span>${esc(t("dag.roundToolCalls"))}</span>${toolChipsHtml}</div>`
      : "";

  const rawDebugEventsHtml = events.length
    ? `
      <details data-dkey="raw-events:${task.id}" ${openDetailKeys.has(`raw-events:${task.id}`) ? "open" : ""} style="margin-top:2px">
        <summary class="text-xs muted" style="cursor:pointer;padding:2px 4px">${esc(t("dag.rawEventsSummary", { count: events.length }))}</summary>
        <div class="session-timeline" style="margin-top:4px">
          ${events
            .slice(-80)
            .map((ev) => {
              const ts = (ev.occurred_at || "").slice(11, 19);
              const stage = ev.payload?.stage ? `[${ev.payload.stage}] ` : "";
              const agentId = ev.payload?.agent_id;
              const targetAgent = ev.payload?.target_agent;
              const assignee = targetAgent || agentId;
              return `<div class="session-timeline-row"${assignee ? ` title="${esc(assignee)}"` : ""}><span class="session-timeline-ts">${esc(ts)}</span><span class="session-timeline-type">${esc(ev.event_type || "")}</span><span>${esc(stage + (ev.summary || ""))}</span></div>`;
            })
            .join("")}
        </div>
      </details>
    `
    : "";

  const attemptsHtml = attempts
    .filter((att) => att.report && (att.report.summary || att.status !== "RUNNING"))
    .map((att) => {
      const rep = att.report || {};
      const st = rep.status || att.status || "UNKNOWN";
      const cls =
        st === "SUCCESS"
          ? "session-bubble-agent"
          : st === "BLOCKED_NEEDS_DECISION"
          ? "session-bubble-blocked"
          : "session-bubble-failed";
      const attLogs = logs.filter((l) => Number(l.attempt_no) === Number(att.attempt_no) && l.filename !== "prompt.md");
      const vres = rep.verification_results || [];
      const changed = rep.git?.changed_files || [];
      const blockers = rep.blockers || [];
      const findings = rep.review_findings || [];

      return `
        <div class="session-bubble ${cls}">
          <div class="session-bubble-head">
            <span>${esc(t("dag.attemptReplyHead", { n: att.attempt_no, agent: rep.agent_id || att.agent_id || agentName }))}</span>
            <span class="pill">${esc(st)} ${rep.finished_at ? `· ${esc(rep.finished_at.slice(11, 19))}` : ""}</span>
          </div>
          <div style="white-space:pre-wrap;word-break:break-word">${esc(rep.summary || t("dag.noSummary"))}</div>
          ${
            blockers.length
              ? `<div style="margin-top:6px;padding:6px 8px;border-radius:6px;background:var(--signal-bg);border:1px solid var(--signal-line);color:var(--signal-ink);font-size:11.5px"><strong>${esc(t("dag.blockersHead"))}</strong><br/>${blockers.map((b) => `• ${esc(b)}`).join("<br/>")}</div>`
              : ""
          }
          ${
            findings.length
              ? `<div class="text-xs" style="margin-top:6px"><strong>${esc(t("dag.findingsHead"))}</strong>${findings.map((f) => `[${esc(f.severity)}] ${esc(f.file)}: ${esc(f.message)}`).join(" ; ")}</div>`
              : ""
          }
          ${
            changed.length
              ? `<div class="text-xs muted" style="margin-top:6px"><strong>${esc(t("dag.codeChangesHead"))}</strong>+${rep.git?.diff_stats?.total_additions || 0} / -${rep.git?.diff_stats?.total_deletions || 0} (${changed.map((c) => `<code>${esc(c.path)}</code>`).join(", ")})</div>`
              : ""
          }
          ${
            vres.length
              ? `<div class="text-xs" style="margin-top:6px">${vres
                  .map(
                    (v) =>
                      `<div>${v.skipped ? esc(t("drawer.tech.verifyNotRun")) : v.passed ? "✅" : "❌"} <code>${esc(v.name)}</code>${v.skipped ? "" : ` (exit=${esc(v.exit_code)})`}${
                        v.output_tail ? `<pre class="session-pre">${esc(v.output_tail)}</pre>` : ""
                      }</div>`
                  )
                  .join("")}</div>`
              : ""
          }
          ${attLogs
            .map((lg) => {
              const dkey = `log:${lg.artifact_id}`;
              const isOpen = openDetailKeys.has(dkey);
              return `
              <details data-dkey="${esc(dkey)}" ${isOpen ? "open" : ""} style="margin-top:6px">
                <summary class="text-xs muted" style="cursor:pointer">${esc(t("dag.viewRawLog", { filename: lg.filename, kind: lg.kind, truncated: lg.truncated ? t("dag.logTruncatedTail") : "" }))}</summary>
                <pre class="session-pre">${esc(lg.content)}</pre>
              </details>
            `;
            })
            .join("")}
        </div>
      `;
    })
    .join("");

  const latestSessionId = [...attempts].reverse().map((a) => a.report?.session_id).find(Boolean) || "";
  const sessionResumeBadge = latestSessionId
    ? `<span class="pill" style="color:var(--ok-ink);border-color:var(--ok-line);background:var(--ok-bg);flex-shrink:0" title="${esc(t("dag.sessionResumeTitle", { id: latestSessionId }))}">${esc(t("dag.sessionResumePill", { shortId: latestSessionId.slice(0, 10) }))}</span><button type="button" id="btn-session-open-terminal" class="btn btn-secondary btn-xs" style="flex-shrink:0" data-open-task-terminal="${esc(task.id)}">${esc(t("dag.openInTerminal"))}</button>`
    : "";

  const baseVerification = spec.verification || { commands: [], require_clean_git_diff: false };
  const specVerifyCommands = Array.isArray(baseVerification.commands) ? baseVerification.commands : [];
  const sessionVerifyPatchHtml =
    canContinue || canRetry
      ? `<div id="session-verify-patch-slot">
          <details id="session-verify-patch-box" class="verify-patch-details session-verify-patch" data-dkey="verify-patch:${esc(task.id)}" data-task-id="${esc(task.id)}" ${openDetailKeys.has(`verify-patch:${task.id}`) ? "open" : ""}>
            <summary class="text-xs muted" style="cursor:pointer">${esc(t("dag.editVerifySummary", { count: specVerifyCommands.length }))}</summary>
            <div class="verify-patch-body">
              <div class="post-merge-command-list" data-verify-cmd-list>${specVerifyCommands.map((cmd, idx) => verificationCommandRowHtml(cmd, idx)).join("")}</div>
              <button type="button" class="btn btn-secondary btn-xs" data-add-command style="margin-top:6px">${esc(t("drawer.addVerifyBtn"))}</button>
              <div class="text-xs post-merge-error verify-patch-error" role="alert"></div>
            </div>
          </details>
        </div>`
      : "";

  const replyBarHtml = canContinue
    ? `
        <div class="session-reply-bar">
          ${sessionResumeBadge}
          <input id="inp-session-followup" class="input" value="${esc(prevDraft)}" placeholder="${esc(
            isAccepted ? t("dag.followupPlaceholderAccepted") : t("dag.followupPlaceholderActive")
          )}" />
          <button id="btn-session-send-followup" class="btn btn-primary btn-xs">${esc(
            isAccepted ? t("dag.btnFollowupAccepted") : t("dag.btnFollowupActive")
          )}</button>
        </div>
      `
    : "";

  bodyEl.innerHTML = `
    <div class="task-session-layout">
      <div class="session-stream">
        ${escalationCalloutHtml(needsOperator, escalationReasons)}
        ${typeof waitingCalloutHtml === "function" ? waitingCalloutHtml(waitingText) : ""}
        ${promptBubbleHtml}
        ${attemptsHtml}
        ${liveActivityHtml}
        ${rawDebugEventsHtml}
      </div>
      ${sessionVerifyPatchHtml}
      ${replyBarHtml}
    </div>
  `;

  const sessionVerifySlot = document.getElementById("session-verify-patch-slot");
  if (sessionVerifySlot) {
    if (prevSessionVerifyBox) {
      sessionVerifySlot.innerHTML = "";
      sessionVerifySlot.append(prevSessionVerifyBox);
    } else {
      const box = document.getElementById("session-verify-patch-box");
      bindVerificationCommandList(box, {
        onDirty: () => {
          const errEl = box?.querySelector(".verify-patch-error");
          if (!errEl) return;
          const { error } = collectVerificationCommands(box.querySelector("[data-verify-cmd-list]"), specVerifyCommands);
          errEl.textContent = error === t("liveTask.cmdMultilineErr") ? error : "";
        },
      });
    }
  }

  const timelineEl = bodyEl.querySelector(".session-timeline");
  if (timelineEl) {
    timelineEl.scrollTop = timelineEl.scrollHeight;
  }
  const streamEl = bodyEl.querySelector(".session-stream");
  if (streamEl) {
    if (wasAtBottom) streamEl.scrollTop = streamEl.scrollHeight;
    else if (hadPreviousStream) streamEl.scrollTop = prevScrollTop;
  }
  const newInput = document.getElementById("inp-session-followup");
  if (newInput && prevFocused) {
    newInput.focus();
    newInput.setSelectionRange(newInput.value.length, newInput.value.length);
  }
  const openTerminalBtn = document.getElementById("btn-session-open-terminal");
  if (openTerminalBtn) {
    openTerminalBtn.addEventListener("click", () => {
      openSessionInTerminal({ project_id: appState.live.projectId, task_id: task.id }, openTerminalBtn);
    });
  }
  const sendBtn = document.getElementById("btn-session-send-followup");
  if (sendBtn && newInput) {
    const submitFollowup = async () => {
      const submittedDraft = newInput.value;
      const txt = submittedDraft.trim();
      if (!txt) {
        showToast(t("dag.followupEmptyToast"), "warn");
        newInput.focus();
        return;
      }
      const extra = {
        message: txt,
        next_target_agent: task.target_agent,
        skipPrompt: true,
      };
      const verifyBox = document.getElementById("session-verify-patch-box");
      const matchingBox = verifyBox && (!verifyBox.dataset.taskId || verifyBox.dataset.taskId === task.id) ? verifyBox : null;
      if (matchingBox && matchingBox.dataset.dirty === "true") {
        const { specPatch, error } = buildVerificationSpecPatch(
          matchingBox.querySelector("[data-verify-cmd-list]"),
          baseVerification
        );
        const errEl = matchingBox.querySelector(".verify-patch-error");
        if (errEl) errEl.textContent = error || "";
        if (error) {
          matchingBox.open = true;
          if (typeof showToast === "function") showToast(error, "warn");
          return;
        }
        if (specPatch) extra.spec_patch = specPatch;
      } else {
        const inheritedError = validateVerificationCommandsList(baseVerification.commands);
        if (inheritedError) {
          if (matchingBox) {
            const errEl = matchingBox.querySelector(".verify-patch-error");
            if (errEl) errEl.textContent = inheritedError;
            matchingBox.open = true;
          }
          if (typeof showToast === "function") showToast(inheritedError, "warn");
          return;
        }
      }
      const res = await runLiveTaskAction(task.id, "continue", extra);
      if (res) {
        const currentInput = document.getElementById("inp-session-followup");
        if (currentInput && currentInput.value === submittedDraft) {
          currentInput.value = "";
        }
        if (newInput && newInput !== currentInput && newInput.value === submittedDraft) {
          newInput.value = "";
        }
      }
    };
    sendBtn.addEventListener("click", submitFollowup);
    newInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        submitFollowup();
      }
    });
  }
}

function renderTaskSessionModal() {
  const modalEl = document.getElementById("task-session-modal");
  const titleEl = document.getElementById("task-session-title");
  const ctrlEl = document.getElementById("task-session-controls");
  const bodyEl = document.getElementById("task-session-body");
  if (!modalEl || !titleEl || !ctrlEl || !bodyEl) return;
  modalEl.classList.toggle("hidden", !appState.taskSessionOpen);
  if (appState.taskSessionOpen) renderTaskSessionDrawer(titleEl, ctrlEl, bodyEl, getAllInventoryMap());
}

function openTaskSessionModal(runId = null, taskId = null) {
  if (runId && taskId) appState.lastTaskRef = { runId, taskId };
  appState.taskSessionOpen = true;
  renderTaskSessionModal();
  const ref = getActiveSessionTaskRef();
  const found = ref ? findRunAndTask(ref.runId, ref.taskId) : null;
  if (found?.task) loadLiveTaskDetail(found.task.id, `${found.task.id}:open:${Date.now()}`, { force: true });
  setTimeout(() => document.getElementById("inp-session-followup")?.focus(), 60);
}

function closeTaskSessionModal() {
  appState.taskSessionOpen = false;
  document.getElementById("task-session-modal")?.classList.add("hidden");
}

function renderRunDagInto(focusedRun, bodyEl, invMap = getAllInventoryMap(), { showApprovalBanner = true } = {}) {
  if (focusedRun && bodyEl) {
    const tasks = focusedRun.tasks || [];
    const ownerMeta = getRunOwnerMeta(focusedRun);

    if (tasks.length === 0) {
      if (ownerMeta.pendingPlanDisconnectedHint) {
        bodyEl.innerHTML = `<div class="info-card text-xs" style="border-color:var(--warn-line);background:var(--warn-bg);color:var(--warn-ink)">${esc(ownerMeta.pendingPlanDisconnectedHint)}</div>`;
      } else {
        bodyEl.innerHTML = `<div class="muted text-xs">${esc(
          isLiveRunOpen(focusedRun) ? t("dag.emptyTasksOpen") : t("dag.emptyTasksClosed")
        )}</div>`;
      }
      return;
    }

    // Collect lanes ordered by canvas agents participating in this Run, then off-canvas agents
    const laneIds = [];
    const pushLane = (aid) => {
      if (aid && !laneIds.includes(aid)) laneIds.push(aid);
    };
    const canvasAgents = (getActiveCanvas()?.cards || [])
      .filter((card) => card.kind === "agent")
      .map((card) => card.entity_id);
    const canvasAgentSet = new Set(canvasAgents);
    const taskLaneId = new Map();
    for (const t of tasks) {
      const target = typeof t.target_agent === "string" ? t.target_agent.trim() : "";
      const laneId = target || t.assignee_agent_id || "__unassigned__";
      taskLaneId.set(t.id, laneId);
    }
    for (const aid of canvasAgents) {
      if (tasks.some((t) => taskLaneId.get(t.id) === aid)) pushLane(aid);
    }
    for (const t of tasks) pushLane(taskLaneId.get(t.id));

    const layerMap = computeDagLayers(tasks);
    const colW = 228;
    const cardW = 192;
    const cardH = 52;
    const cardPadY = 8;
    const cardGapY = 8;
    const rowStepY = cardH + cardGapY;
    const leftOffset = 18;
    const labelW = 162;
    const maxLayer = Math.max(0, ...Array.from(layerMap.values()));

    // Stack multiple tasks in the same (lane, layer) cell vertically; grow row height with slot count
    const cellCounts = new Map();
    const laneMaxSlots = laneIds.map(() => 1);
    const rawCoords = new Map(); // taskId -> { laneIdx, x, y }
    for (const t of tasks) {
      const laneIdx = laneIds.indexOf(taskLaneId.get(t.id));
      const layer = layerMap.get(t.id) || 0;
      const cellKey = `${laneIdx}:${layer}`;
      const slot = cellCounts.get(cellKey) || 0;
      cellCounts.set(cellKey, slot + 1);
      if (slot + 1 > laneMaxSlots[laneIdx]) laneMaxSlots[laneIdx] = slot + 1;
      const x = leftOffset + layer * colW;
      const y = cardPadY + slot * rowStepY;
      rawCoords.set(t.id, { laneIdx, x, y });
    }

    const laneHeights = laneMaxSlots.map(
      (slots) => cardPadY * 2 + slots * cardH + Math.max(0, slots - 1) * cardGapY
    );
    const laneTops = [];
    let totalHeight = 0;
    for (let i = 0; i < laneHeights.length; i++) {
      laneTops.push(totalHeight);
      totalHeight += laneHeights[i];
    }

    const coords = new Map();
    for (const [taskId, rc] of rawCoords.entries()) {
      coords.set(taskId, {
        laneIdx: rc.laneIdx,
        x: rc.x,
        y: rc.y,
        absX: labelW + rc.x,
        absY: laneTops[rc.laneIdx] + rc.y,
      });
    }

    const totalCellsWidth = Math.max(640, (maxLayer + 1) * colW + leftOffset * 2);

    // Build cross-swimlane dependency SVG paths
    const depPaths = [];
    for (const t of tasks) {
      const dst = coords.get(t.id);
      if (!dst) continue;
      for (const depId of t.depends_on || []) {
        const src = coords.get(depId);
        if (!src) continue;
        const x1 = src.absX + cardW;
        const y1 = src.absY + cardH / 2;
        const x2 = dst.absX;
        const y2 = dst.absY + cardH / 2;
        const dx = Math.max(30, Math.abs(x2 - x1) * 0.48);
        depPaths.push(
          `<path class="swimlane-dep-path" stroke="${esc(focusedRun.color)}" d="M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}" marker-end="url(#dag-arrow)" />`
        );
      }
    }

    const tasksById = new Map(tasks.map((tk) => [tk.id, tk]));
    const rowsHtml = laneIds
      .map((aid, laneIdx) => {
        const isOffCanvas = !canvasAgentSet.has(aid);
        const agent = invMap.get(aid);
        const st = isOffCanvas ? "OFFLINE" : (getEffectiveAgentStatus(agent).state || "IDLE");
        const laneHeight = laneHeights[laneIdx];
        const laneTasks = tasks.filter((tk) => taskLaneId.get(tk.id) === aid);
        const displayName = isOffCanvas ? (aid === "__unassigned__" ? t("run.unassigned") : aid) : (agent?.name || aid);
        const laneIcon = aid !== "__unassigned__" && typeof agentIconForAgent === "function" ? agentIconForAgent(agent || aid) : "";
        const cardsHtml = laneTasks
          .map((tk) => {
            const c = coords.get(tk.id);
            const rawStatus = tk.raw_status || tk.status;
            const mergeCheck = rawStatus === "MERGE_VERIFYING" && typeof projectMergeChecks === "function"
              ? projectMergeChecks(appState.live.projectId)?.active?.find((item) => item.task_id === tk.id && item.run_id === focusedRun.id) || null
              : null;
            const statusInfo = typeof taskStatusLine === "function"
              ? taskStatusLine(tk, { tasksById, mergeCheck, invMap })
              : { phase: "—", text: statusText(rawStatus), tone: "neutral" };
            const hasWaiting = Boolean(tk.waiting && (rawStatus === "QUEUED" || rawStatus === "BLOCKED_DEPS" || rawStatus === "PENDING_DEPS"));
            const isSel =
              appState.selection?.type === "task" &&
              appState.selection.runId === focusedRun.id &&
              appState.selection.taskId === tk.id;
            const phaseLabel = statusInfo.phase && statusInfo.phase !== "—" ? statusInfo.phase : statusText(rawStatus);
            return `
              <div class="dag-task-card tstatus-${esc(tk.status)} ${tk.needs_operator ? "needs-operator" : ""} ${hasWaiting ? "has-waiting" : ""} ${isSel ? "selected-task" : ""} ${tk.archived_at ? "is-archived" : ""}"
                   style="left:${c.x}px; top:${c.y}px; --run-color:${esc(focusedRun.color)}"
                   data-dag-run="${esc(focusedRun.id)}"
                   data-dag-task="${esc(tk.id)}"
                   title="${esc(statusInfo.text)}">
                <div class="dag-card-top">
                  <span>${esc(phaseLabel)}</span>
                  ${explorePillHtml(tk)}
                  ${tk.needs_operator ? `<span class="pill pill-needs-operator" style="padding:0 4px;font-size:9.5px">${esc(t("dag.waitingOperatorPill"))}</span>` : ""}
                </div>
                <div class="dag-card-title">${esc(tk.title)}</div>
                <div class="${hasWaiting ? "dag-card-waiting" : `dag-card-status tone-${esc(statusInfo.tone)}`}">${esc(statusInfo.text)}</div>
              </div>
            `;
          })
          .join("");

        return `
          <div class="swimlane-row${isOffCanvas ? " is-offcanvas" : ""}" style="min-height:${laneHeight}px" data-lane-id="${esc(aid)}"${isOffCanvas ? ' data-lane-offcanvas="true"' : ""}>
            <div class="swimlane-agent-label"${isOffCanvas ? "" : ` data-lane-agent="${esc(aid)}"`}>
              <span class="status-dot status-${esc(st)}"></span>
              <div style="min-width:0">
                <div class="swimlane-agent-name" title="${esc(displayName)}">${laneIcon}${esc(displayName)}</div>
                <div class="muted text-xs">${esc(t("run.taskCount", { count: laneTasks.length }))}${isOffCanvas ? ` · <span class="swimlane-offcanvas-tag">${esc(t("dag.offCanvasTag"))}</span>` : ""}</div>
              </div>
            </div>
            <div class="swimlane-cells" style="min-width:${totalCellsWidth}px; min-height:${laneHeight}px">${cardsHtml}</div>
          </div>
        `;
      })
      .join("");

    const pendingApprovalTasks = tasks.filter((tk) => (tk.raw_status || tk.status) === "AWAITING_APPROVAL");
    const approvalBannerHtml = showApprovalBanner && pendingApprovalTasks.length
      ? `
        <div class="dag-approval-banner">
          <span>🔒 <strong>${esc(t("run.approvalTitle"))}</strong>${esc(t("run.approvalCount", { count: pendingApprovalTasks.length }))}</span>
          <div class="dag-approval-banner-actions">
            <button class="btn btn-success btn-xs" data-approve-dag="${esc(focusedRun.id)}">${esc(t("run.approveBtn"))}</button>
            <button class="btn btn-secondary btn-xs" data-reject-dag="${esc(focusedRun.id)}">${esc(t("run.rejectDagBtn"))}</button>
          </div>
        </div>
      `
      : "";

    bodyEl.innerHTML = `
      ${approvalBannerHtml}
      <div class="swimlane-wrap" style="min-width:${labelW + totalCellsWidth}px">
        <svg class="swimlane-svg" width="${labelW + totalCellsWidth}" height="${totalHeight}">
          <defs>
            <marker id="dag-arrow" markerWidth="8" markerHeight="8" refX="7" refY="3" orient="auto">
              <polygon points="0 0, 8 3, 0 6" fill="${esc(focusedRun.color)}" />
            </marker>
          </defs>
          ${depPaths.join("")}
        </svg>
        ${rowsHtml}
      </div>
    `;

    bodyEl.querySelectorAll("[data-approve-dag]").forEach((btn) => {
      btn.addEventListener("click", () => approveLiveRunDag(btn.dataset.approveDag));
    });
    bodyEl.querySelectorAll("[data-reject-dag]").forEach((btn) => {
      btn.addEventListener("click", () => rejectLiveRunDag(btn.dataset.rejectDag));
    });

    bodyEl.querySelectorAll("[data-dag-task]").forEach((el) => {
      el.addEventListener("click", () => {
        if (typeof openTaskDrawer === "function") {
          openTaskDrawer(el.dataset.dagRun, el.dataset.dagTask);
        } else {
          appState.focusedRunId = el.dataset.dagRun;
          appState.selection = { type: "task", runId: el.dataset.dagRun, taskId: el.dataset.dagTask };
          appState.lastTaskRef = { runId: el.dataset.dagRun, taskId: el.dataset.dagTask };
          renderAll({ forceInspector: true });
        }
      });
    });
    bodyEl.querySelectorAll("[data-lane-agent]").forEach((el) => {
      el.addEventListener("click", () => {
        appState.selection = { type: "card", id: el.dataset.laneAgent };
        if (typeof setStudioMode === "function") setStudioMode("build");
        else renderAll({ forceInspector: true });
      });
    });
    return;
  }
}
