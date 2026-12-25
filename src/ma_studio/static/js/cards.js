/* Topology Studio · Card bodies, account badges and quota. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Agent Account Badge, Quota Ring & Popover ---------------- */

const ACCOUNT_STALE_MS = 15 * 60 * 1000;
const ACCOUNT_OBSERVED_GAP_MS = 60 * 1000;
const QUOTA_RING_RADIUS = 15;
const QUOTA_RING_CIRCUMFERENCE = 2 * Math.PI * QUOTA_RING_RADIUS;

const accountPopoverState = {
  el: null,
  agentId: null,
  pinned: false,
  hideTimer: null,
  globalBound: false,
};

const accountRefreshStates = new Map();

function getAccountRefreshState(agentId) {
  if (!accountRefreshStates.has(agentId)) {
    accountRefreshStates.set(agentId, { loading: false, feedback: null });
  }
  return accountRefreshStates.get(agentId);
}

function updateAgentLiveAccount(agentId, account) {
  if (!agentId || !account || typeof account !== "object") return;
  for (const node of appState.nodeHub.nodes || []) {
    for (const ex of node.executors || []) {
      if (ex.agent_id === agentId) {
        ex.account = account;
      }
    }
  }
  for (const liveW of appState.live.workers || []) {
    if (liveW.agent_id === agentId) {
      liveW.account = account;
    }
  }
}

function resolveAgentLiveExecutor(agentId) {
  if (!agentId) return null;
  for (const node of appState.nodeHub.nodes || []) {
    const ex = (node.executors || []).find((e) => e.agent_id === agentId);
    if (ex && ex.account && typeof ex.account === "object") {
      return ex;
    }
  }
  const liveW = (appState.live.workers || []).find((w) => w.agent_id === agentId);
  if (liveW && liveW.account && typeof liveW.account === "object") {
    return liveW;
  }
  return null;
}

function resolveAgentLiveAccount(agentId) {
  const ex = resolveAgentLiveExecutor(agentId);
  return ex ? accountForExecutor(ex) : null;
}

function isClaudeCodeExecutor(executor) {
  return executor?.executor_type === "claude_code";
}

function isBrainRoleAgent(agentId) {
  if (!agentId || typeof getCanvasAgentRoleInfo !== "function") return false;
  const agent = (appState.data?.inventory?.agents || []).find((a) => a.id === agentId);
  if (!agent) return false;
  return Boolean(getCanvasAgentRoleInfo(agent)?.isBrain);
}

function accountForExecutor(executor) {
  const account = executor.account;
  if (account.source !== "agy usage") return account;

  const model = (executor.model_hint || "").trim().toLowerCase();
  const group = model.startsWith("gemini") ? "Gemini " : /^(claude|gpt)/.test(model) ? "Claude/GPT " : "";
  const all = account.windows || [];
  if (!group) return { ...account, windows: bestQuotaGroup(all), all_windows: all };
  const windows = all
    .filter((window) => window.name?.startsWith(group))
    .map((window) => ({ ...window, name: window.name.slice(group.length) }));
  return { ...account, windows };
}

/** B148: without a chosen model nobody knows which model group the CLI uses. Like the Broker (B53), count the group
 *  with the most left: the Agent is out of quota only when every group is. */
function bestQuotaGroup(windows, nowMs = Date.now()) {
  const groups = new Map();
  for (const w of windows) {
    const name = w.group || "";
    groups.set(name, [...(groups.get(name) || []), w]);
  }
  const left = (group) => Math.min(...group.map((w) => getEffectiveWindowPercent(w, nowMs) ?? Infinity));
  const known = [...groups.values()].filter((group) => Number.isFinite(left(group)));
  return known.sort((a, b) => left(b) - left(a))[0] || windows;
}

function getEffectiveWindowPercent(win, nowMs) {
  if (!win || win.remaining_percent === null || win.remaining_percent === undefined) {
    return null;
  }
  const num = Number(win.remaining_percent);
  if (!Number.isFinite(num)) return null;
  if (win.resets_at) {
    const resetMs = Date.parse(win.resets_at);
    if (Number.isFinite(resetMs) && resetMs <= nowMs) {
      return 100;
    }
  }
  return Math.max(0, Math.min(100, num));
}

function getQuotaColorClass(percent, isStale) {
  if (isStale || percent === null) return "quota-stale";
  if (percent > 50) return "quota-green";
  if (percent >= 20) return "quota-amber";
  return "quota-red";
}

function computeAccountQuotaSummary(account, nowMs = Date.now()) {
  const checkedMs = account?.checked_at ? Date.parse(account.checked_at) : NaN;
  const isStale = !Number.isFinite(checkedMs) || nowMs - checkedMs > ACCOUNT_STALE_MS;
  const windows = Array.isArray(account?.windows) ? account.windows : [];
  let minPercent = null;
  for (const w of windows) {
    const eff = getEffectiveWindowPercent(w, nowMs);
    if (eff === null) continue;
    if (minPercent === null || eff < minPercent) {
      minPercent = eff;
    }
  }
  const colorClass = getQuotaColorClass(minPercent, isStale);
  return { minPercent, isStale, colorClass, windows };
}

function formatAgeAgo(iso, nowMs = Date.now()) {
  if (!iso) return t("common.unknown");
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return t("common.unknown");
  const diffMin = Math.max(0, Math.floor((nowMs - ts) / 60000));
  if (diffMin < 1) return t("cards.ageZero");
  if (diffMin < 60) return t("cards.ageMin", { m: diffMin });
  const hours = Math.floor(diffMin / 60);
  const remMin = diffMin % 60;
  if (hours < 24) return remMin ? t("cards.ageHourMin", { h: hours, m: remMin }) : t("cards.ageHour", { h: hours });
  const days = Math.floor(hours / 24);
  const remHours = hours % 24;
  return remHours ? t("cards.ageDayHour", { d: days, h: remHours }) : t("cards.ageDay", { d: days });
}

function formatLocalTimeHHMM(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

/* F70: who uses an Env now and how many calls wait for it, from the Broker's lock table; "" when nobody does. */
function envLockHtml(envId) {
  const lock = appState.live.connected ? appState.live.envLocks?.[envId] : null;
  const holders = lock?.holders || [];
  const waiting = lock?.waiting?.length || 0;
  if (!holders.length && !waiting) return "";
  const mode = (row) => t(row.mode === "exclusive" ? "envLock.exclusive" : "envLock.shared");
  const inUse = holders.map((row) =>
    t("envLock.inUse", { task: row.task_id, mode: mode(row), time: formatLocalTimeHHMM(row.since * 1000) })).join(t("common.listSep"));
  const waitingText = waiting ? t("envLock.waiting", { count: waiting }) : "";
  const full = [inUse, waitingText].filter(Boolean).join(t("common.listSep"));
  const exclusive = holders.some((row) => row.mode === "exclusive");
  return `<div class="node-card-lock${exclusive ? " is-exclusive" : ""}" data-env-lock title="${esc(full)}">
    <span class="node-card-lock-text">${esc(inUse)}</span>${waitingText ? `<span class="node-card-flag is-warn">${esc(waitingText)}</span>` : ""}
  </div>`;
}

function formatRelativeFuture(iso, nowMs = Date.now()) {
  if (!iso) return "";
  const ts = Date.parse(iso);
  if (!Number.isFinite(ts)) return "";
  const diffMs = ts - nowMs;
  if (diffMs <= 0) return t("cards.resetPassed");
  const totalMin = Math.ceil(diffMs / 60000);
  if (totalMin < 60) return t("cards.futureMin", { m: totalMin });
  const totalHours = Math.floor(totalMin / 60);
  const remMin = totalMin % 60;
  if (totalHours < 24) {
    return remMin ? t("cards.futureHourMin", { h: totalHours, m: remMin }) : t("cards.futureHour", { h: totalHours });
  }
  const days = Math.floor(totalHours / 24);
  const remHours = totalHours % 24;
  return remHours ? t("cards.futureDayHour", { d: days, h: remHours }) : t("cards.futureDay", { d: days });
}

function formatLocalDateTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

/** The balance of an account paid by use, in words; "" when none was read. The workbench shows more of it. */
function balanceText(account) {
  const signs = { CNY: "¥", USD: "$" };
  const amounts = (account?.balance?.amounts || []).map((one) => `${signs[one.currency] || `${one.currency} `}${one.amount}`);
  return account?.balance ? t("cards.balance", { amount: amounts.join(t("common.listSep")) || "0" }) : "";
}

/* B97: node hub quota pill. Claude's quota cannot be refreshed on demand, but the value read from the official
   output of the tasks it ran is real: show it like any other, with a note, and the note alone when there is none. */
function renderExecutorQuotaPill(executor) {
  if (!executor) return "";
  const noRefresh = executor.quota_refresh_supported === false;
  const noRefreshText = esc(t("cards.quotaNoOnDemandRefresh"));
  const account = executor.account ? accountForExecutor(executor) : null;
  if (account?.balance) return `<span class="pill pill-account-api" title="${esc(formatLocalDateTime(account.balance.read_at))}">${esc(balanceText(account))}</span>`;
  if (account?.auth_mode === "api") return `<span class="pill pill-account-api">API</span>`;
  const summary = account?.auth_mode === "subscription" ? computeAccountQuotaSummary(account) : null;
  if (noRefresh && summary?.minPercent == null) {
    return `<span class="pill quota-stale quota-no-refresh">${noRefreshText}</span>`;
  }
  if (!summary) return "";

  const { minPercent, colorClass, isStale } = summary;
  const label = minPercent === null ? t("cards.remainingUnknown") : t("cards.remainingPct", { pct: Math.round(minPercent) });
  const pill = `<span class="pill ${colorClass}"${noRefresh ? ` title="${noRefreshText}"` : ""}>${esc(label)}${isStale ? esc(t("cards.staleSuffix")) : ""}</span>`;
  return noRefresh ? `${pill}<span class="muted text-xs quota-no-refresh">${noRefreshText}</span>` : pill;
}

/** The quota ring of an Agent card: what is left in its tightest window, with the popover of every window on hover.
 *  "" when the account reports no number (an API key, a CLI that does not say): no ring stands for "unknown". */
function renderAgentQuotaRingHtml(agentId) {
  const account = appState.live.connected ? resolveAgentLiveAccount(agentId) : null;
  if (account?.balance) return `<span class="pill pill-account-api" title="${esc(formatLocalDateTime(account.balance.read_at))}">${esc(balanceText(account))}</span>`;
  if (account?.auth_mode !== "subscription") return "";
  const { minPercent, colorClass, isStale } = computeAccountQuotaSummary(account);
  if (minPercent === null) return "";
  const pct = Math.round(minPercent);
  const offset = QUOTA_RING_CIRCUMFERENCE * (1 - minPercent / 100);
  const label = t("cards.quotaRingAria", { label: t("cards.remainingPct", { pct }) }) + (isStale ? t("cards.staleSuffix") : "");
  return `
    <button type="button" class="agent-account-trigger quota-ring ${colorClass}" data-account-agent="${esc(agentId)}"
            aria-label="${esc(label)}" aria-haspopup="dialog">
      <svg class="quota-ring-svg" viewBox="0 0 36 36" aria-hidden="true">
        <circle class="quota-ring-track" cx="18" cy="18" r="${QUOTA_RING_RADIUS}" />
        ${pct > 0 ? `<circle class="quota-ring-arc" cx="18" cy="18" r="${QUOTA_RING_RADIUS}"
                stroke-dasharray="${QUOTA_RING_CIRCUMFERENCE.toFixed(2)}" stroke-dashoffset="${offset.toFixed(2)}" />` : ""}
      </svg>
      <span class="quota-ring-val" aria-hidden="true">${pct}</span>
    </button>
  `;
}

/** B76: the Broker already counts executors with the same account label as one quota; say with whom it is shared. */
function sharedAccountNote(executor) {
  const peers = executor?.shares_account_with || [];
  return peers.length ? t("cards.quotaShared", { agents: peers.join(t("common.listSep")) }) : "";
}

function renderAccountPopoverContent(agentId) {
  const executor = resolveAgentLiveExecutor(agentId);
  const account = executor ? accountForExecutor(executor) : null;
  if (!account) return "";
  const nowMs = Date.now();
  const modeLabel =
    account.auth_mode === "subscription"
      ? t("cards.subAccountLabel")
      : account.auth_mode === "api"
      ? t("cards.apiAccountLabel")
      : t("cards.accountLabel");
  const { isStale } = computeAccountQuotaSummary(account, nowMs);
  const windows = account.all_windows || account.windows || [];

  const isClaudeEmpty = account.auth_mode === "subscription" && isClaudeCodeExecutor(executor);
  const emptyQuotaText = isClaudeEmpty
    ? isBrainRoleAgent(agentId)
      ? t("cards.claudeBrainEmptyQuotaHint")
      : t("cards.claudeEmptyQuotaHint")
    : t("cards.noQuotaWindows");

  const windowsHtml = windows.length
    ? `<div class="account-popover-windows">
        ${windows
          .map((w) => {
            const eff = getEffectiveWindowPercent(w, nowMs);
            const resetPassed = w.resets_at && Number.isFinite(Date.parse(w.resets_at)) && Date.parse(w.resets_at) <= nowMs;
            const wColor = getQuotaColorClass(eff, isStale);
            const pctStr = eff === null ? t("cards.windowDisabled") : t("cards.remainingPct", { pct: Math.round(eff) });
            let resetLine = t("cards.noResetTime");
            if (w.resets_at) {
              const localStr = formatLocalDateTime(w.resets_at);
              const relStr = formatRelativeFuture(w.resets_at, nowMs);
              resetLine = resetPassed
                ? t("cards.resetPassedDetail", { local: localStr, rel: relStr })
                : t("cards.resetDetail", { local: localStr, rel: relStr });
            }
            return `
              <div class="account-popover-row">
                <div class="account-popover-row-top">
                  <span class="account-popover-wname">${esc(w.name || "window")}</span>
                  <span class="account-popover-wpct ${wColor}">${esc(pctStr)}</span>
                </div>
                <div class="account-popover-wreset">${esc(resetLine)}</div>
              </div>
            `;
          })
          .join("")}
        ${account.all_windows ? `<div class="account-popover-wreset">${esc(t("cards.quotaNoModel"))}</div>` : ""}
      </div>`
    : `<div class="account-popover-empty">${esc(emptyQuotaText)}</div>`;

  const checkedMs = account.checked_at ? Date.parse(account.checked_at) : NaN;
  const observedMs = account.observed_at ? Date.parse(account.observed_at) : NaN;
  const checkedText = account.checked_at
    ? t("cards.lastChecked", { age: formatAgeAgo(account.checked_at, nowMs) })
    : t("cards.lastCheckedUnknown");
  const showObservedSession =
    Number.isFinite(checkedMs) &&
    Number.isFinite(observedMs) &&
    checkedMs - observedMs > ACCOUNT_OBSERVED_GAP_MS;
  const observedLine = showObservedSession
    ? `<div class="account-popover-observed" title="${esc(formatLocalDateTime(account.observed_at))}">${esc(t("cards.observedSession", { time: formatLocalTimeHHMM(account.observed_at) }))}</div>`
    : "";
  const refreshState = getAccountRefreshState(agentId);
  const refreshFeedbackHtml = refreshState.feedback
    ? `<div class="${refreshState.feedback.kind === "warn" ? "account-popover-feedback-warn" : "account-popover-error"}">${esc(refreshState.feedback.text)}</div>`
    : "";
  const errorHtml = account.error ? `<div class="account-popover-error">${esc(account.error)}</div>` : "";

  return `
    <div class="account-popover-head">
      <span>${esc(modeLabel)}</span>
      ${account.source ? `<span class="account-popover-source">${esc(account.source)}</span>` : ""}
    </div>
    ${windowsHtml}
    ${sharedAccountNote(executor) ? `<div class="account-popover-wreset">${esc(sharedAccountNote(executor))}</div>` : ""}
    <div class="account-popover-meta">
      <div class="account-popover-meta-row">
        <div class="account-popover-times">
          <div>${esc(checkedText)}${isStale ? esc(t("cards.staleSuffix")) : ""}</div>
          ${observedLine}
        </div>
        <button type="button"
                class="btn btn-secondary btn-xs account-refresh-btn${refreshState.loading ? " is-loading" : ""}"
                data-refresh-agent="${esc(agentId)}"
                ${refreshState.loading ? "disabled" : ""}>
          <span class="account-refresh-icon" aria-hidden="true">⟳</span>
          <span>${esc(refreshState.loading ? t("cards.rechecking") : t("cards.recheckNow"))}</span>
        </button>
      </div>
    </div>
    ${refreshFeedbackHtml}
    ${errorHtml}
  `;
}

function refreshOpenAccountPopover() {
  if (!accountPopoverState.agentId || !accountPopoverState.el || accountPopoverState.el.classList.contains("hidden")) {
    return;
  }
  const activeTrigger = document.querySelector(
    `.agent-account-trigger[data-account-agent="${CSS.escape(accountPopoverState.agentId)}"]`
  );
  if (activeTrigger) {
    openAccountPopover(activeTrigger, accountPopoverState.agentId, { pinned: accountPopoverState.pinned });
  } else {
    closeAccountPopover();
  }
}

async function triggerAgentAccountRefresh(agentId) {
  const state = getAccountRefreshState(agentId);
  if (state.loading) return;
  state.loading = true;
  state.feedback = null;
  if (accountPopoverState.agentId === agentId) {
    accountPopoverState.pinned = true;
    refreshOpenAccountPopover();
  }

  try {
    const res = await fetch(`/api/live/agents/${encodeURIComponent(agentId)}/refresh-account`, {
      method: "POST",
      headers: studioHeaders({ "Content-Type": "application/json" }),
    });
    let payload = null;
    try {
      payload = await res.json();
    } catch (_) {
      payload = null;
    }

    if (res.ok && payload && payload.account && typeof payload.account === "object") {
      const nextAccount = {
        ...payload.account,
        ...(payload.checked_at !== undefined ? { checked_at: payload.checked_at } : {}),
        ...(payload.observed_at !== undefined ? { observed_at: payload.observed_at } : {}),
      };
      state.loading = false;
      state.feedback = null;
      updateAgentLiveAccount(agentId, nextAccount);
      renderCanvas();
      return;
    }

    state.loading = false;
    if (res.status === 429) {
      const retryRaw = payload?.retry_after ?? res.headers.get("Retry-After");
      const retrySec = Number(retryRaw);
      const msg =
        Number.isFinite(retrySec) && retrySec > 0
          ? t("cards.retryAfterSec", { sec: Math.ceil(retrySec) })
          : (typeof payload?.detail === "string" && payload.detail) || t("cards.rateLimited");
      state.feedback = { kind: "warn", text: msg };
    } else {
      const detail =
        (typeof payload?.detail === "string" && payload.detail) ||
        (typeof payload?.error === "string" && payload.error) ||
        `HTTP ${res.status}`;
      state.feedback = { kind: "error", text: detail };
    }
    if (accountPopoverState.agentId === agentId) {
      refreshOpenAccountPopover();
    }
  } catch (err) {
    state.loading = false;
    state.feedback = { kind: "error", text: err?.message || t("cards.requestFailed") };
    if (accountPopoverState.agentId === agentId) {
      refreshOpenAccountPopover();
    }
  }
}

function ensureAccountPopoverEl() {
  if (!accountPopoverState.el) {
    const el = document.createElement("div");
    el.id = "agent-account-popover";
    el.className = "account-popover hidden";
    el.setAttribute("role", "dialog");
    el.addEventListener("mouseenter", () => {
      clearTimeout(accountPopoverState.hideTimer);
    });
    el.addEventListener("mouseleave", () => {
      if (!accountPopoverState.pinned) {
        scheduleCloseAccountPopover();
      }
    });
    el.addEventListener("click", (e) => {
      const btn = e.target.closest && e.target.closest(".account-refresh-btn[data-refresh-agent]");
      if (!btn) return;
      e.stopPropagation();
      const targetAgentId = btn.dataset.refreshAgent;
      if (targetAgentId) {
        triggerAgentAccountRefresh(targetAgentId);
      }
    });
    document.body.appendChild(el);
    accountPopoverState.el = el;
  }
  if (!accountPopoverState.globalBound) {
    accountPopoverState.globalBound = true;
    document.addEventListener("mousedown", (e) => {
      if (!accountPopoverState.agentId) return;
      if (accountPopoverState.el && accountPopoverState.el.contains(e.target)) return;
      if (e.target.closest && e.target.closest(".agent-account-trigger")) return;
      closeAccountPopover();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && accountPopoverState.agentId) {
        closeAccountPopover();
      }
    });
  }
  return accountPopoverState.el;
}

function positionAccountPopover(popoverEl, triggerEl) {
  const rect = triggerEl.getBoundingClientRect();
  popoverEl.style.left = "0px";
  popoverEl.style.top = "0px";
  const popRect = popoverEl.getBoundingClientRect();
  const margin = 8;
  let left = rect.left;
  if (left + popRect.width > window.innerWidth - margin) {
    left = Math.max(margin, window.innerWidth - popRect.width - margin);
  }
  let top = rect.bottom + 6;
  if (top + popRect.height > window.innerHeight - margin) {
    top = Math.max(margin, rect.top - popRect.height - 6);
  }
  popoverEl.style.left = `${Math.round(left)}px`;
  popoverEl.style.top = `${Math.round(top)}px`;
}

function openAccountPopover(triggerEl, agentId, { pinned = false } = {}) {
  const html = renderAccountPopoverContent(agentId);
  if (!html) {
    closeAccountPopover();
    return;
  }
  clearTimeout(accountPopoverState.hideTimer);
  const el = ensureAccountPopoverEl();
  el.innerHTML = html;
  el.classList.remove("hidden");
  accountPopoverState.agentId = agentId;
  if (pinned) accountPopoverState.pinned = true;
  positionAccountPopover(el, triggerEl);
}

function scheduleCloseAccountPopover() {
  clearTimeout(accountPopoverState.hideTimer);
  accountPopoverState.hideTimer = setTimeout(() => {
    if (!accountPopoverState.pinned) {
      closeAccountPopover();
    }
  }, 150);
}

function closeAccountPopover() {
  clearTimeout(accountPopoverState.hideTimer);
  if (accountPopoverState.agentId) {
    const refreshState = accountRefreshStates.get(accountPopoverState.agentId);
    if (refreshState && !refreshState.loading) {
      refreshState.feedback = null;
    }
  }
  accountPopoverState.agentId = null;
  accountPopoverState.pinned = false;
  if (accountPopoverState.el) {
    accountPopoverState.el.classList.add("hidden");
  }
}

const AGENT_PRODUCT_LABELS = {
  claude_code: "Claude Code",
  codex: "Codex",
  agy: "AGY",
  dsh: "DeepSeek Harness",
  cursor: "Cursor",
  aider: "Aider",
  openhands: "OpenHands",
  openai_api: "OpenAI API",
  generic_mcp: "Generic MCP",
  acp: "ACP",
  mock: "Mock",
};

function formatAgentProductLabel(agent, liveWorker = null) {
  const raw = resolveAgentProviderType(agent, liveWorker);
  return AGENT_PRODUCT_LABELS[raw] || raw || "";
}

/** The model the Agent runs with, as its Worker reports it (an accepted setting, not a pending one on the canvas);
 *  the card's own setting only when no Worker has the Agent. "" when neither names one: the CLI decides. */
function agentCardModel(agent, liveWorker = null) {
  if (!liveWorker) return String(agent.provider?.model_hint || "").trim();
  return String(liveWorker.model_hint || liveWorker.default_model || "").trim();
}

function formatAgentStatusSummary(agent, liveWorker = null, taskEntries = [], nowMs = Date.now()) {
  const effStatus = getEffectiveAgentStatus(agent);
  const st = effStatus?.state || "UNKNOWN";

  // 1. Check real quota exhaustion (from queued task waiting reason or live account windows)
  const quotaTask = (taskEntries || []).find(
    (entry) => entry?.task?.status === "QUEUED" && entry?.task?.waiting?.reason === "quota"
  )?.task;
  if (quotaTask) {
    const resumeIso = quotaTask.waiting?.resume_at || quotaTask.waiting?.resets_at || "";
    const rel = resumeIso ? formatRelativeFuture(resumeIso, nowMs) : "";
    const text = rel && rel !== t("cards.resetPassed") ? t("cards.quotaExhaustedWithReset", { rel }) : t("cards.quotaExhausted");
    return { text, tone: "quota" };
  }
  const account = resolveAgentLiveAccount(agent.id);
  if (account && account.auth_mode === "subscription") {
    const { minPercent, isStale, windows } = computeAccountQuotaSummary(account, nowMs);
    if (!isStale && minPercent === 0) {
      const resetCandidates = windows
        .filter((w) => getEffectiveWindowPercent(w, nowMs) === 0 && w.resets_at)
        .map((w) => ({ iso: w.resets_at, ms: Date.parse(w.resets_at) }))
        .filter((x) => Number.isFinite(x.ms) && x.ms > nowMs)
        .sort((a, b) => a.ms - b.ms);
      const rel = resetCandidates.length ? formatRelativeFuture(resetCandidates[0].iso, nowMs) : "";
      const text = rel && rel !== t("cards.resetPassed") ? t("cards.quotaExhaustedWithReset", { rel }) : t("cards.quotaExhausted");
      return { text, tone: "quota" };
    }
  }

  // 2. Running task / live state
  const runningTask = (taskEntries || []).find((entry) => entry?.task?.status === "RUNNING")?.task || null;
  if (runningTask || st === "RUNNING") {
    const title = runningTask?.title || effStatus?.current_task || "";
    const stage = runningTask?.stage || "";
    if (stage === "VERIFYING") {
      return { text: title ? t("cards.stageVerifyWithTitle", { title }) : t("cards.stageVerify"), tone: "" };
    }
    if (stage === "PREPARING_WORKTREE") {
      return { text: title ? t("cards.stagePrepareWithTitle", { title }) : t("cards.stagePrepare"), tone: "" };
    }
    return { text: title ? t("cards.stageCodeWithTitle", { title }) : t("agentState.RUNNING"), tone: "" };
  }
  if (st === "FAULT") {
    return { text: effStatus?.error_detail ? t("cards.stageFaultWithDetail", { detail: effStatus.error_detail }) : t("health.DEGRADED"), tone: "fault" };
  }
  if (st === "OFFLINE") {
    // A Brain card that is no executor has no executor state to show: once activated it shows the Brain's own (B122).
    const brain = liveWorker ? null : liveBrainForAgent(agent);
    if (brain && !brain.revoked_at) {
      const driver = getBrainDriverInfo(brain, null, { agent });
      return { text: driver.label, tone: driver.isDisconnected ? "offline" : "" };
    }
    return { text: t("agentState.OFFLINE"), tone: "offline" };
  }
  if (st === "IDLE") {
    return { text: t("agentState.IDLE"), tone: "" };
  }
  return { text: "", tone: "" };
}

/** Where the project's code came from, as the Broker records it: the node directory it was imported from (F60),
 *  else the card's source directory on the Broker's machine, else only the Broker's repository (a pushed import).
 *  Empty while the project has no code or is not registered. */
function projectSourceText(entity) {
  const project = (appState.live.projects || []).find((p) => p.project_id === entity.project_id);
  const source = project?.node_source;
  if (source) return t("pd.sourceNode", { node: source.node_id, path: source.path });
  const path = String(entity.path || "").trim();
  if (project?.config?.upstream) return t("upstream.source", { url: project.config.upstream.url });
  if (path) return t("pd.sourceLocalPath", { path });
  return project?.integration_commit ? t("pd.sourceBrokerRepo") : "";
}

const projectAheadReads = new Map(); // projectId -> the integration commit the undelivered count was read for

/** Commits of the integration branch the project's source does not have yet (what Deliver would bring there), or null.
 *  Read once per integration commit, through the sync plan the project panel uses, never on a timer. */
function projectUndeliveredCount(project) {
  if (!appState.live.connected || !project?.integration_commit || typeof loadSyncPlan !== "function") return null;
  const id = project.project_id;
  if (projectAheadReads.get(id) !== project.integration_commit) {
    projectAheadReads.set(id, project.integration_commit);
    loadSyncPlan(id);
  }
  const ahead = syncPlans.get(id)?.plan?.ahead;
  return Number.isFinite(ahead) ? ahead : null;
}

/** What landing would run, as the Broker picks it: the landing, default, then post-merge commands. */
function projectHasVerification(project) {
  const config = project?.config || {};
  return [config.land_verification_commands, config.default_verification_commands, config.post_merge_verification?.commands]
    .some((commands) => Array.isArray(commands) && commands.length > 0);
}

function projectCardFlagsHtml(projectId) {
  const project = (appState.live.projects || []).find((p) => p.project_id === projectId);
  if (!appState.live.connected || !project) return "";
  const undelivered = projectUndeliveredCount(project);
  const flags = [
    undelivered > 0 ? `<span class="node-card-flag" data-undelivered>${esc(t("cards.undelivered", { count: undelivered }))}</span>` : "",
    project.integration_commit && !projectHasVerification(project)
      ? `<span class="node-card-flag is-warn" data-no-verification title="${esc(t("cards.noVerificationHint"))}">${esc(t("cards.noVerification"))}</span>` : "",
  ].join("");
  return flags ? `<div class="node-card-flags">${flags}</div>` : "";
}

function renderCanvas() {
  const emptyGuideEl = document.getElementById("canvas-empty-guide");
  if (appState.viewLayer === "infra") {
    emptyGuideEl?.classList.add("hidden");
    renderInfraCanvas();
    return;
  }
  applyStageTransform();
  const canvas = getActiveCanvas();
  emptyGuideEl?.classList.toggle("hidden", canvas.cards.length > 0);
  const invMap = getAllInventoryMap();
  const overlay = computeExecutionOverlay();
  const cardLayer = document.getElementById("node-layer");

  // Render floating focus banner
  const banner = document.getElementById("focus-banner");
  if (overlay.selectedTaskInfo.task) {
    const { run, task } = overlay.selectedTaskInfo;
    banner.style.setProperty("--focus-color", run.color);
    banner.innerHTML = `
      <span class="run-color-dot" style="background:${esc(run.color)}"></span>
      <span>${t("cards.focusTaskBanner", { code: esc(task.code), title: esc(task.title), runCode: esc(run.code) })}</span>
      <button id="btn-clear-focus" class="btn btn-ghost btn-xs">${esc(t("cards.exitFocus"))}</button>
    `;
    banner.classList.remove("hidden");
    document.getElementById("btn-clear-focus").addEventListener("click", () => {
      appState.selection = null;
      renderAll();
    });
  } else if (overlay.focusedRun) {
    const run = overlay.focusedRun;
    banner.style.setProperty("--focus-color", run.color);
    banner.innerHTML = `
      <span class="run-color-dot" style="background:${esc(run.color)}"></span>
      <span>${t("cards.focusRunBanner", { code: esc(run.code), title: esc(run.title) })}</span>
      <button id="btn-clear-focus" class="btn btn-ghost btn-xs">${esc(t("cards.viewAll"))}</button>
    `;
    banner.classList.remove("hidden");
    document.getElementById("btn-clear-focus").addEventListener("click", () => {
      appState.focusedRunId = null;
      renderAll();
    });
  } else {
    banner.classList.add("hidden");
  }

  cardLayer.innerHTML = canvas.cards
    .map((placed) => {
      const entity = invMap.get(placed.entity_id);
      if (!entity) return "";
      const isSelected = appState.selection?.type === "card" && appState.selection.id === entity.id;
      const isHighlighted = overlay.highlightedCards.has(entity.id);
      const dimmedClass = overlay.focusActive && !isHighlighted ? "node-dimmed" : "";
      const focusRingClass = overlay.focusActive && isHighlighted ? "node-focus-ring" : "";
      const focusStyle = focusRingClass ? `--focus-color:${esc(overlay.focusColor)};` : "";

      if (entity.kind === "agent") {
        const effStatus = getEffectiveAgentStatus(entity);
        const st = effStatus.state || "IDLE";
        const taskEntries = overlay.agentTasksMap.get(entity.id) || [];
        const roleInfo = getCanvasAgentRoleInfo(entity);
        const liveMatchedW = (appState.live.workers || []).find((w) => w.agent_id === entity.id) || null;
        const productLabel = formatAgentProductLabel(entity, liveMatchedW);
        const productIcon = typeof agentIconForAgent === "function" ? agentIconForAgent(entity, liveMatchedW) : "";
        const productLine = [productLabel, agentCardModel(entity, liveMatchedW)].filter(Boolean).join(" · ");
        const statusSummary = formatAgentStatusSummary(entity, liveMatchedW, taskEntries);
        const statusDotTitle = getAgentStatusDotTitle(entity, effStatus);
        const statusToneCls = statusSummary.tone ? ` is-${statusSummary.tone}` : "";

        return `
          <div class="graph-node kind-agent state-${esc(st)} ${isSelected ? "selected" : ""} ${dimmedClass} ${focusRingClass}"
               data-entity-id="${esc(entity.id)}"
               style="left:${placed.x}px; top:${placed.y}px; ${focusStyle}">
            <div class="port port-left" data-port-entity="${esc(entity.id)}" data-port-side="left" title="${esc(t("cards.dragToConnect"))}"></div>
            <div class="port port-right" data-port-entity="${esc(entity.id)}" data-port-side="right" title="${esc(t("cards.dragToConnect"))}"></div>
            <div class="node-head">
              <div class="node-head-left">
                <span class="status-dot status-${esc(st)}" title="${esc(statusDotTitle)}"></span>
                ${productIcon}<span class="node-title" title="${esc(entity.name)}">${esc(entity.name)}</span>
              </div>
              ${roleInfo.isBrain ? `<span class="node-kind-tag tag-agent">Brain</span>` : ""}
            </div>
            <div class="node-body node-body-agent">
              <div class="node-body-main">
                ${productLine ? `<div class="node-card-product is-line" title="${esc(productLine)}">${esc(productLine)}</div>` : ""}
                ${statusSummary.text ? `<div class="node-card-status${statusToneCls}" title="${esc(statusSummary.text)}">${esc(statusSummary.text)}</div>` : ""}
              </div>
              ${renderAgentQuotaRingHtml(entity.id)}
            </div>
          </div>
        `;
      }

      if (entity.kind === "project") {
        const wts = overlay.projectWorktreesMap.get(entity.id) || [];
        const mergeData = entity.project_id ? projectMergeChecks(entity.project_id) : null;
        const runningCheck = mergeData?.active?.find((item) => item.status === "RUNNING");
        const codeState = entity.project_id ? projectCodeState(entity.project_id) : null;
        const projectStatusLine = codeState
          ? codeState.text
          : runningCheck
          ? t("ts.mergeVerifying")
          : wts.length > 0
          ? t("cards.projectTasksRunning", { count: wts.length })
          : "";
        const projectStatusTone = codeState?.tone ? ` is-${codeState.tone}` : "";
        const projectSource = projectSourceText(entity);
        // F61: whether this canvas governs the project, as the Broker's state has it.
        const governing = projectGoverningOn(entity.project_id, canvas.id);
        const governingLine = governingLineText(governing);
        return `
          <div class="graph-node kind-project ${isSelected ? "selected" : ""} ${dimmedClass} ${focusRingClass}"
               data-entity-id="${esc(entity.id)}"
               style="left:${placed.x}px; top:${placed.y}px; ${focusStyle}">
            <div class="port port-left" data-port-entity="${esc(entity.id)}" data-port-side="left" title="${esc(t("cards.dragToConnect"))}"></div>
            <div class="port port-right" data-port-entity="${esc(entity.id)}" data-port-side="right" title="${esc(t("cards.dragToConnect"))}"></div>
            <div class="node-head">
              <div class="node-head-left">
                <span class="dot dot-dir"></span>
                <span class="node-title" title="${esc(entity.name)}">${esc(entity.name)}</span>
              </div>
              <span class="node-kind-tag tag-project">${esc(t("cards.kindProject"))}</span>
            </div>
            <div class="node-body">
              ${projectSource ? `<div class="node-card-product" data-project-source title="${esc(projectSource)}">${esc(projectSource)}</div>` : ""}
              ${governingLine ? `<div class="node-card-product${governing.status === "governing" ? "" : " is-warn"}" data-project-governing="${esc(governing.status)}" title="${esc(governingLine)}">${esc(governingLine)}</div>` : ""}
              ${projectStatusLine ? `<div class="node-card-status${projectStatusTone}" title="${esc(projectStatusLine)}">${esc(projectStatusLine)}</div>` : ""}
              ${entity.project_id ? projectCardFlagsHtml(entity.project_id) : ""}
            </div>
          </div>
        `;
      }

      const envSt = entity.status?.state || "";
      const envDotHtml = envSt
        ? `<span class="status-dot status-${esc(envSt)}" title="${esc(entity.status?.detail || envSt)}"></span>`
        : `<span class="dot dot-env"></span>`;
      const envProduct = [
        entity.env_type || "",
        entity.host ? `${entity.host}${entity.port ? ":" + entity.port : ""}` : "",
      ].filter(Boolean).join(" · ");
      const envStatusLine =
        envSt === "IDLE"
          ? entity.status?.latency_ms !== undefined
            ? t("cards.envOnlineLatency", { ms: entity.status.latency_ms })
            : t("cards.envOnline")
          : envSt === "FAULT"
          ? t("cards.envUnreachable")
          : "";
      const envToneCls = envSt === "FAULT" ? " is-fault" : "";

      return `
        <div class="graph-node kind-env ${isSelected ? "selected" : ""} ${dimmedClass} ${focusRingClass}"
             data-entity-id="${esc(entity.id)}"
             style="left:${placed.x}px; top:${placed.y}px; ${focusStyle}">
          <div class="port port-left" data-port-entity="${esc(entity.id)}" data-port-side="left" title="${esc(t("cards.dragToConnect"))}"></div>
          <div class="port port-right" data-port-entity="${esc(entity.id)}" data-port-side="right" title="${esc(t("cards.dragToConnect"))}"></div>
          <div class="node-head">
            <div class="node-head-left">
              ${envDotHtml}
              <span class="node-title" title="${esc(entity.name)}">${esc(entity.name)}</span>
            </div>
            <span class="node-kind-tag tag-env">${esc(t("cards.kindEnv"))}</span>
          </div>
          <div class="node-body">
            ${envProduct ? `<div class="node-card-product">${esc(envProduct)}</div>` : ""}
            ${envStatusLine ? `<div class="node-card-status${envToneCls}">${esc(envStatusLine)}</div>` : ""}
            ${envLockHtml(entity.id)}
          </div>
        </div>
      `;
    })
    .join("");

  bindCardEvents();
  renderEdges(overlay);
}

function getCardGeometryMap() {
  const geom = new Map();
  const canvas = getActiveCanvas();
  for (const placed of canvas.cards) {
    const el = document.querySelector(`.graph-node[data-entity-id="${CSS.escape(placed.entity_id)}"]`);
    const w = el ? el.offsetWidth : 268;
    const h = el ? el.offsetHeight : 120;
    geom.set(placed.entity_id, { x: placed.x, y: placed.y, w, h });
  }
  return geom;
}

function computeBezier(srcG, dstG) {
  let sx, sy, dx, dy;
  const srcCenterX = srcG.x + srcG.w / 2;
  const dstCenterX = dstG.x + dstG.w / 2;

  if (dstCenterX >= srcCenterX) {
    sx = srcG.x + srcG.w;
    dx = dstG.x;
  } else {
    sx = srcG.x;
    dx = dstG.x + dstG.w;
  }
  sy = srcG.y + srcG.h / 2;
  dy = dstG.y + dstG.h / 2;

  const ctrl = Math.max(55, Math.abs(dx - sx) * 0.45);
  const c1x = dstCenterX >= srcCenterX ? sx + ctrl : sx - ctrl;
  const c2x = dstCenterX >= srcCenterX ? dx - ctrl : dx + ctrl;

  const path = `M ${sx} ${sy} C ${c1x} ${sy}, ${c2x} ${dy}, ${dx} ${dy}`;
  const midX = 0.125 * sx + 0.375 * c1x + 0.375 * c2x + 0.125 * dx;
  const midY = 0.125 * sy + 0.375 * sy + 0.375 * dy + 0.125 * dy;
  return { path, midX, midY };
}

function renderEdges(overlayArg = null) {
  const overlay = overlayArg || computeExecutionOverlay();
  const canvas = getActiveCanvas();
  const geom = getCardGeometryMap();
  const invMap = getAllInventoryMap();
  const edgeLayer = document.getElementById("edge-layer");

  edgeLayer.innerHTML = canvas.edges
    .map((edge) => {
      const srcG = geom.get(edge.source);
      const dstG = geom.get(edge.target);
      if (!srcG || !dstG) return "";

      const { path, midX, midY } = computeBezier(srcG, dstG);
      const isSelected = appState.selection?.type === "edge" && appState.selection.id === edge.id;
      const isHosted = edge.permission === "hosted-on";
      const isInert = isProjectEnvPair(invMap.get(edge.source), invMap.get(edge.target));  // drawn, but faint
      const isCodeOrReadOnly = ["worktree-rw", "read-write", "read-only", "inspect-only", "review-only"].includes(edge.permission);
      const dimmed =
        overlay.focusActive && !(overlay.highlightedCards.has(edge.source) && overlay.highlightedCards.has(edge.target));

      const classes = ["edge-path"];
      if (isHosted) classes.push("edge-hosted");
      if (isCodeOrReadOnly) classes.push("edge-dashed");
      if (isSelected) classes.push("edge-selected");
      if (isInert) classes.push("edge-inert");
      if (dimmed) classes.push("edge-dimmed");


      let marker = "";
      if (edge.direction === "directed") {
        marker = isSelected
          ? 'marker-end="url(#arrow-selected)"'
          : isHosted
          ? 'marker-end="url(#arrow-hosted)"'
          : 'marker-end="url(#arrow-default)"';
      }

      const dirSymbol = edge.direction === "directed" ? "→" : "↔";
      const labelText = `${dirSymbol} ${edge.permission}`;
      const labelWidth = Math.max(66, labelText.length * 7 + 16);

      return `
        <g data-edge-id="${esc(edge.id)}">
          <path class="edge-path-hit" data-edge-hit="${esc(edge.id)}" d="${path}" />
          <path class="${classes.join(" ")}" d="${path}" ${marker} />
          <g class="edge-label-group ${isSelected ? "selected" : ""} ${dimmed ? "edge-dimmed" : ""}"
             data-edge-hit="${esc(edge.id)}"
             transform="translate(${midX}, ${midY})">
            <rect class="edge-label-bg" x="${-labelWidth / 2}" y="-10" width="${labelWidth}" height="20" />
            <text class="edge-label-text" x="0" y="0">${esc(labelText)}</text>
          </g>
        </g>
      `;
    })
    .join("");

  edgeLayer.querySelectorAll("[data-edge-hit]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      appState.selection = { type: "edge", id: el.dataset.edgeHit };
      renderCanvas();
      renderInspector();
    });
  });
}

function bindCardEvents() {
  const canvas = getActiveCanvas();

  // Sub-task chip clicks take precedence over card drag
  document.querySelectorAll("[data-chip-run][data-chip-task]").forEach((chipEl) => {
    chipEl.addEventListener("mousedown", (e) => e.stopPropagation());
    chipEl.addEventListener("click", (e) => {
      e.stopPropagation();
      if (typeof openTaskDrawer === "function") {
        openTaskDrawer(chipEl.dataset.chipRun, chipEl.dataset.chipTask);
      } else {
        appState.selection = {
          type: "task",
          runId: chipEl.dataset.chipRun,
          taskId: chipEl.dataset.chipTask,
        };
        renderAll();
      }
    });
  });

  // Account badge / quota ring popover triggers
  document.querySelectorAll(".agent-account-trigger[data-account-agent]").forEach((triggerEl) => {
    const agentId = triggerEl.dataset.accountAgent;
    triggerEl.addEventListener("mousedown", (e) => e.stopPropagation());
    triggerEl.addEventListener("mouseenter", () => {
      if (!accountPopoverState.pinned || accountPopoverState.agentId === agentId) {
        openAccountPopover(triggerEl, agentId, { pinned: false });
      }
    });
    triggerEl.addEventListener("mouseleave", () => {
      if (!accountPopoverState.pinned) {
        scheduleCloseAccountPopover();
      }
    });
    triggerEl.addEventListener("focus", () => {
      openAccountPopover(triggerEl, agentId, { pinned: false });
    });
    triggerEl.addEventListener("blur", () => {
      if (!accountPopoverState.pinned) {
        scheduleCloseAccountPopover();
      }
    });
    triggerEl.addEventListener("click", (e) => {
      e.stopPropagation();
      if (accountPopoverState.pinned && accountPopoverState.agentId === agentId) {
        closeAccountPopover();
      } else {
        openAccountPopover(triggerEl, agentId, { pinned: true });
      }
    });
  });

  // Refresh open popover if its agent is still rendered
  if (accountPopoverState.agentId && accountPopoverState.el && !accountPopoverState.el.classList.contains("hidden")) {
    const activeTrigger = document.querySelector(
      `.agent-account-trigger[data-account-agent="${CSS.escape(accountPopoverState.agentId)}"]`
    );
    if (activeTrigger) {
      openAccountPopover(activeTrigger, accountPopoverState.agentId, { pinned: accountPopoverState.pinned });
    } else {
      closeAccountPopover();
    }
  }

  document.querySelectorAll(".graph-node").forEach((cardEl) => {
    const entityId = cardEl.dataset.entityId;
    cardEl.addEventListener("mousedown", (e) => {
      if (
        e.target.classList.contains("port") ||
        e.target.closest("[data-chip-task]") ||
        e.target.closest(".agent-account-trigger")
      ) {
        return;
      }
      e.stopPropagation();
      appState.selection = { type: "card", id: entityId };
      const placed = canvas.cards.find((card) => card.entity_id === entityId);
      if (!placed) return;
      if (isCanvasLayoutLocked()) {  // a phone opens the card's settings, it never drags
        openPhoneInspector(entityId);
        return;
      }
      appState.draggingCard = {
        entityId,
        startMouseX: e.clientX,
        startMouseY: e.clientY,
        origX: placed.x,
        origY: placed.y,
        moved: false,
      };
      renderCanvas();
      renderInspector();
    });
  });

  document.querySelectorAll(".port").forEach((portEl) => {
    portEl.addEventListener("mousedown", (e) => {
      e.stopPropagation();
      if (isCanvasLayoutLocked()) return;  // no new connections on a phone
      const sourceId = portEl.dataset.portEntity;
      const side = portEl.dataset.portSide;
      const geom = getCardGeometryMap().get(sourceId);
      if (!geom) return;
      const sx = side === "right" ? geom.x + geom.w : geom.x;
      const sy = geom.y + geom.h / 2;
      appState.connecting = { sourceId, sx, sy, currX: sx, currY: sy };
    });
    portEl.addEventListener("mouseup", (e) => {
      if (!appState.connecting) return;
      e.stopPropagation();
      finishConnection(portEl.dataset.portEntity);
    });
  });

  document.querySelectorAll(".graph-node").forEach((cardEl) => {
    cardEl.addEventListener("mouseup", (e) => {
      if (!appState.connecting) return;
      e.stopPropagation();
      finishConnection(cardEl.dataset.entityId);
    });
  });
}

function finishConnection(targetId) {
  if (isCanvasLayoutLocked()) {
    appState.connecting = null;
    return;
  }
  const conn = appState.connecting;
  appState.connecting = null;
  document.getElementById("temp-edge").classList.add("hidden");
  if (!conn || conn.sourceId === targetId) return;

  const canvas = getActiveCanvas();
  const invMap = getAllInventoryMap();
  const dup = canvas.edges.find(
    (e) =>
      (e.source === conn.sourceId && e.target === targetId) ||
      (e.source === targetId && e.target === conn.sourceId)
  );
  if (dup) {
    appState.selection = { type: "edge", id: dup.id };
    showToast(t("cards.edgeDuplicateToast"), "warn");
    renderCanvas();
    renderInspector();
    return;
  }

  const sourceEntity = invMap.get(conn.sourceId);
  const targetEntity = invMap.get(targetId);
  const edgeConfig = defaultEdgeConfig(sourceEntity, targetEntity);
  if (!edgeConfig) {
    showToast(t("cards.projectEnvNoEdgeToast"), "info");
    return;
  }
  const newEdge = {
    id: `edge-${Date.now().toString(36)}`,
    source: conn.sourceId,
    target: targetId,
    ...edgeConfig,
  };
  canvas.edges.push(newEdge);
  appState.selection = { type: "edge", id: newEdge.id };
  scheduleSave();
  renderAll();
  showToast(t("cards.edgeCreatedToast", { src: sourceEntity.name, dst: targetEntity.name }), "success");
}
