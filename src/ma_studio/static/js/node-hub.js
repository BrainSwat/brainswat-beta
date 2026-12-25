/* Topology Studio · 节点中心: pairing, Agents, diagnostics. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Zero-Config Node Onboarding & Live Debugger ---------------- */

let refreshAllQuotasInFlight = false;

async function refreshAllNodeQuotas(event) {
  if (refreshAllQuotasInFlight) return;
  refreshAllQuotasInFlight = true;
  event.currentTarget.disabled = true;
  try {
    const { results } = await apiFetch("/api/live/accounts/refresh-all", { method: "POST" });
    const counts = { queued: 0, rate_limited: 0, offline: 0, unsupported: 0 };
    for (const result of results) counts[result.status]++;
    const reasons = ["rate_limited", "offline", "unsupported"]
      .filter((status) => counts[status] > 0)
      .map((status) => t(`nh.refreshAllQuotas.${status}`, { count: counts[status] }));
    const summary = t("nh.refreshAllQuotas.summary", { queued: counts.queued, skipped: results.length - counts.queued });
    const details = reasons.length ? t("nh.refreshAllQuotas.reasons", { reasons: reasons.join(t("common.listSep")) }) : "";
    showToast(summary + details);
  } catch (err) {
    showToast(t("nh.refreshAllQuotas.failed", { message: err.message }), "error");
  } finally {
    refreshAllQuotasInFlight = false;
    const button = document.getElementById("btn-nh-refresh-all-quotas");
    if (button) button.disabled = false;
  }
}

async function refreshNodeHubData({ silent = false } = {}) {
  try {
    const res = await apiFetch("/api/live/nodes");
    appState.nodeHub.networkMode = res.network_mode || "local";
    appState.nodeHub.nodes = res.nodes || [];
    appState.nodeHub.brokerVersion = res.broker_version || null;
    appState.nodeHub.brokerBuild = res.broker_build || null;
    if (!appState.nodeHub.selectedNodeId && appState.nodeHub.nodes.length > 0) {
      appState.nodeHub.selectedNodeId = appState.nodeHub.nodes[0].node_id;
    }
    if (appState.nodeHub.open) renderNodeHubModal();
    return res;
  } catch (err) {
    if (!silent) showToast(t("nh.loadNodesFailed", { message: err.message }), "error");
    return null;
  }
}

/* B82: Worker version and build as reported to the Broker; `version_status` is the Broker's comparison with itself. */
function shortBuildId(build) {
  return build ? String(build).slice(0, 12) : "";
}

function nodeVersionInfo(node) {
  const version = node?.worker_version || "";
  const build = shortBuildId(node?.worker_build);
  const status = version ? node?.version_status || "current" : "unknown";
  if (status === "unknown") {
    return { status, label: t("nh.version.unknown"), title: t("nh.version.unknownTitle") };
  }
  let label = t("nh.version.pill", { version }) + (build ? t("nh.version.build", { build }) : "");
  let title = label;
  if (status === "outdated") {
    label += ` · ${t("nh.version.outdated")}`;
    title = t("nh.version.outdatedTitle", {
      version: appState.nodeHub.brokerVersion || "?",
      build: shortBuildId(appState.nodeHub.brokerBuild) || "?",
    });
  }
  return { status, label, title };
}

function nodeVersionPillHtml(node) {
  const info = nodeVersionInfo(node);
  const warn = info.status === "outdated"
    ? ` style="color:var(--warn-ink);background:var(--warn-bg);border-color:var(--warn-line)"`
    : "";
  return `<span class="pill node-version-pill version-${esc(info.status)}" title="${esc(info.title)}"${warn}>${esc(info.label)}</span>`;
}

/* F58: upgrade a remote Worker to the Broker's staged release. Every state shown comes from the Broker (P1). */
const NODE_UPGRADE_REASON_KEYS = {
  "This is the built-in Worker. Upgrade the Broker instead.": "nh.upgrade.reason.builtIn",
  "Worker node is offline": "nh.upgrade.reason.offline",
  "Worker already runs this build": "nh.upgrade.reason.current",
  "Worker has an active lease. Wait until idle.": "nh.upgrade.reason.busy",
  "Worker upgrade is in progress": "nh.upgrade.reason.inProgress",
  "Worker is too old to upgrade itself. Install the new version by hand once.": "nh.upgrade.reason.tooOld",
  "Broker releases directory is missing": "nh.upgrade.reason.noRelease",
};
/* B131 ①: why an upgrade ended without installing; the minutes come from the Broker's or the Worker's own limit. */
const NODE_UPGRADE_FAILURES = [
  [/^The Worker did not pick up the upgrade request within (\d+) min$/, "nh.upgrade.failure.notPickedUp"],
  [/^No result from the Worker within (\d+) min of the upgrade request$/, "nh.upgrade.failure.noResult"],
  [/^Worker stayed busy for (\d+) min; the upgrade did not start$/, "nh.upgrade.failure.busy"],
];
const NODE_UPGRADE_RESULT_SHOWN_MS = 24 * 3600 * 1000;

function nodeUpgradeReasonText(reason) {
  const key = NODE_UPGRADE_REASON_KEYS[reason];
  return key ? t(key) : String(reason || "");
}

function nodeUpgradeFailureText(detail) {
  for (const [pattern, key] of NODE_UPGRADE_FAILURES) {
    const match = pattern.exec(String(detail || ""));
    if (match) return t(key, { minutes: match[1] });
  }
  return String(detail || "");
}

function nodeUpgradeTarget(version, build) {
  const shortBuild = shortBuildId(build);
  return `${version || "?"}${shortBuild ? ` · ${shortBuild}` : ""}`;
}

function nodeUpgradeStatusHtml(latest, now) {
  if (!latest) return "";
  const target = nodeUpgradeTarget(latest.to_version, latest.to_build);
  const pill = (tone, text, title = "") =>
    `<span class="pill" style="color:var(--${tone}-ink);background:var(--${tone}-bg);border-color:var(--${tone}-line)" title="${esc(title)}">${esc(text)}</span>`;
  if (latest.state === "in_progress") {
    return `<div class="node-upgrade-status">${pill("warn", t(latest.waiting_idle ? "nh.upgrade.waitingIdle" : "nh.upgrade.inProgress", { target }), latest.requested_at || "")}</div>`;
  }
  if (latest.state === "lost") {
    return `<div class="node-upgrade-status">${pill("danger", t("nh.upgrade.lost", { target }), latest.detail || latest.requested_at || "")}
      <div class="text-xs" style="color:var(--danger-ink)">${esc(t("nh.upgrade.lostHint"))}</div>
    </div>`;
  }
  const finishedAt = Date.parse(latest.finished_at || "");
  if (!Number.isFinite(finishedAt) || now - finishedAt > NODE_UPGRADE_RESULT_SHOWN_MS) return "";
  if (latest.state === "passed") {
    return `<div class="node-upgrade-status">${pill("ok", t("nh.upgrade.passed", { target }), latest.finished_at)}</div>`;
  }
  return `<div class="node-upgrade-status">${pill("danger", t("nh.upgrade.failed", { target }), latest.finished_at)}
    ${latest.detail ? `<div class="text-xs" style="overflow-wrap:anywhere;color:var(--danger-ink)" title="${esc(latest.detail)}">${esc(nodeUpgradeFailureText(latest.detail))}</div>` : ""}
  </div>`;
}

/** The upgrade block of a node card: latest result, and a button while the Worker differs from the Broker. */
function renderNodeUpgradeCard(node, now = Date.now()) {
  if (!node || node.is_embedded) return "";
  const latest = node.latest_upgrade || null;
  // Unanswered (in progress, or lost after it): the Broker refuses a second request, so offer no button.
  const inProgress = latest?.state === "in_progress" || latest?.state === "lost";
  const status = nodeVersionInfo(node).status;
  const behind = status === "outdated" || (status === "unknown" && node.node_status === "ONLINE");
  const statusHtml = nodeUpgradeStatusHtml(latest, now);
  const showButton = behind && !inProgress;
  if (!statusHtml && !showButton) return "";
  const reason = node.upgrade_available ? "" : nodeUpgradeReasonText(node.upgrade_unavailable_reason);
  const target = nodeUpgradeTarget(appState.nodeHub.brokerVersion, appState.nodeHub.brokerBuild);
  const buttonHtml = showButton
    ? `<button type="button" class="btn btn-secondary btn-xs" data-upgrade-node="${esc(node.node_id)}"
        ${node.upgrade_available ? "" : "disabled"} title="${esc(reason)}">${esc(t("nh.upgrade.button", { target }))}</button>
      ${reason ? `<div class="muted text-xs">${esc(reason)}</div>` : ""}`
    : "";
  return `<div class="info-card node-upgrade-card">${statusHtml}${buttonHtml}</div>`;
}

function bindNodeUpgradeButtons(root) {
  root.querySelectorAll("[data-upgrade-node]").forEach((btn) => {
    btn.addEventListener("mousedown", (e) => e.stopPropagation());
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      requestNodeUpgrade(btn.dataset.upgradeNode);
    });
  });
}

async function requestNodeUpgrade(nodeId) {
  const target = nodeUpgradeTarget(appState.nodeHub.brokerVersion, appState.nodeHub.brokerBuild);
  if (!confirm(t("nh.upgrade.confirm", { node: nodeId, target }))) return false;
  try {
    await apiFetch(`/api/live/nodes/${encodeURIComponent(nodeId)}/upgrade`, { method: "POST" });
    showToast(t("nh.upgrade.requestedToast", { node: nodeId }), "info");
  } catch (err) {
    const reason = err.status === 401 || err.status === 403 ? t("nh.upgrade.authRequired") : nodeUpgradeReasonText(err.message);
    showToast(t("nh.upgrade.refusedToast", { node: nodeId, reason }), "error");
  }
  await refreshNodeHubData({ silent: true });
  await refreshLiveSnapshot({ silent: true });
  return true;
}

function defaultNodeHubTab() {
  const nodes = appState.nodeHub.nodes || [];
  if (nodes.length === 1 && (nodes[0].network_mode || "local") === "local") {
    return "executors";
  }
  return "pair";
}

// B46: claims route by Agent ID across nodes, so a name used on two nodes races for the same tasks.
function nodesSharingAgentId(nodeId, agentId) {
  return (appState.nodeHub.nodes || [])
    .filter((node) => node.node_id !== nodeId)
    .filter((node) =>
      [...(node.configured_executors || []), ...(node.executors || [])].some((ex) => ex.agent_id === agentId),
    )
    .map((node) => node.node_id);
}

function isDiscoveredToolEnabled(tool, agentId, managedExecutors = [], liveExecutors = []) {
  const normId = String(agentId || "").trim().toLowerCase();
  const toolType = String(tool?.executor_type || "").trim().toLowerCase();
  if (!normId || !toolType) return false;
  const list = managedExecutors.length ? managedExecutors : liveExecutors;
  return list.some((ex) => {
    const live = liveExecutors.find((l) => l.agent_id === ex.agent_id);
    const exType = String(
      (live?.executor_type && live.executor_type !== "custom" ? live.executor_type : ex.executor_type) ||
        live?.executor_type ||
        ""
    )
      .trim()
      .toLowerCase();
    const exId = String(ex.agent_id || "").trim().toLowerCase();
    return exId === normId && exType === toolType;
  });
}

// The type of another executor already holding this ID on the node, or "": saving would turn it into this type in
// place, and its canvas card would still describe the old one (an ACP guide rule).
function agentIdTypeConflict(agentId, executorType, configured = [], live = []) {
  const id = String(agentId || "").trim().toLowerCase();
  const type = String(executorType || "").trim().toLowerCase();
  const held = [...configured, ...live].find((ex) => String(ex.agent_id || "").trim().toLowerCase() === id);
  const heldType = String(held?.executor_type || "").trim().toLowerCase();
  return heldType && heldType !== type ? heldType : "";
}

const MANAGED_CLI_PRODUCTS = [
  { executor_type: "claude_code", name: "Claude Code CLI", binary: "claude", recommended_agent_id: "local-claude-1" },
  { executor_type: "codex", name: "Codex CLI", binary: "codex", recommended_agent_id: "local-codex-1" },
  { executor_type: "agy", name: "AGY CLI / SDK", binary: "agy", recommended_agent_id: "local-agy-1" },
];
// DeepSeek Harness is shown as its Worker reports it: an older Worker, which does not, cannot install it either.
const MANAGED_CLI_SET = new Set([...MANAGED_CLI_PRODUCTS.map((p) => p.executor_type), "dsh", "codebuddy"]);
/** The name a tool is installed under: an ACP agent goes by its program. */
const cliOfTool = (tool) => String((tool?.executor_type === "acp" ? tool.binary : tool?.executor_type) || "");
const CLI_DIAG_KINDS = new Set(["install_cli", "update_cli"]);

function buildNodeHubToolList(node) {
  const scanned = node?.discovered_tools || [];
  if (scanned.length === 0) return [];
  const seen = new Set();
  const list = [];
  for (const tool of scanned) {
    const etype = cliOfTool(tool);
    if (tool.available || MANAGED_CLI_SET.has(etype)) {
      list.push(tool);
      if (MANAGED_CLI_SET.has(etype)) seen.add(etype);
    }
  }
  for (const spec of MANAGED_CLI_PRODUCTS) {
    if (!seen.has(spec.executor_type)) {
      list.push({
        ...spec,
        available: false,
        version: null,
        login_state: "unknown",
        login_command: "",
        install_supported: true,
        update_supported: true,
        docs_url: "",
      });
    }
  }
  return list;
}

function getNodeCliDiagnostics(node) {
  if (!node?.node_id) return [];
  const cached = appState.nodeHub.cliDiagnosticsByNode?.[node.node_id];
  const source = Array.isArray(cached) ? cached : (node.recent_diagnostics || []);
  return source.filter((d) => d && CLI_DIAG_KINDS.has(d.kind));
}

function latestCliDiagnostic(node, cli) {
  return getNodeCliDiagnostics(node).find((d) => d.payload?.cli === cli) || null;
}

function activeNodeCliDiagnostic(node) {
  return getNodeCliDiagnostics(node).find((d) => d.status === "PENDING" || d.status === "RUNNING") || null;
}

function formatCliDiagnosticSummary(summary, status) {
  const raw = String(summary || "").trim();
  const match = raw.match(/^([a-z_]+):\s*(.*)$/s);
  if (match) {
    const code = match[1];
    const detail = match[2].trim();
    if (code === "installed") return { tone: "ok", text: t("nh.cli.result.installed", { detail }) };
    if (code === "updated") return { tone: "ok", text: t("nh.cli.result.updated", { detail }) };
    if (code === "already_current") return { tone: "ok", text: t("nh.cli.result.already_current", { detail }) };
    if (code === "installed_not_on_path") return { tone: "warn", text: t("nh.cli.result.installed_not_on_path") };
    if (code === "missing_prerequisite") return { tone: "danger", text: t("nh.cli.result.missing_prerequisite", { detail }) };
    if (code === "no_node") return { tone: "danger", text: t("nh.cli.result.missing_prerequisite", { detail: detail.replace(/^\w+:\s*/, "") }) };
    if (code === "unsupported") return { tone: "warn", text: t("nh.cli.result.unsupported", { detail }) };
    if (code === "failed") return { tone: "danger", text: t("nh.cli.result.failed", { detail }) };
  }
  return { tone: status === "PASSED" ? "ok" : "danger", text: raw || t(`nh.diagStatus.${status}`) };
}

function renderCliDiagnosticStatusHtml(diag) {
  if (!diag) return "";
  const actionLabel = diag.kind === "update_cli" ? t("nh.cli.actionUpdate") : t("nh.cli.actionInstall");
  if (diag.status === "PENDING" || diag.status === "RUNNING") {
    const key = diag.status === "PENDING" ? "nh.cli.statusPending" : "nh.cli.statusRunning";
    return `<div class="nh-cli-status" data-cli-diag-status="${esc(diag.status)}">
      <span class="pill pill-warn">⏳ ${esc(t(key, { action: actionLabel }))}</span>
    </div>`;
  }
  const formatted = formatCliDiagnosticSummary(diag.result?.summary, diag.status);
  const outputLog = String(diag.result?.output_log || "").trim();
  const pillStyle = `color:var(--${formatted.tone}-ink);background:var(--${formatted.tone}-bg);border-color:var(--${formatted.tone}-line)`;
  return `<div class="nh-cli-status" data-cli-diag-status="${esc(diag.status)}">
    <div class="nh-cli-result-msg" style="${pillStyle}">${esc(formatted.text)}</div>
    ${
      outputLog
        ? `<details class="nh-cli-output">
            <summary class="text-xs muted">${esc(t("nh.cli.outputTail"))}</summary>
            <pre class="live-verify-log">${esc(outputLog)}</pre>
          </details>`
        : ""
    }
  </div>`;
}

function getCliActionState(node, tool, liveExecutors = []) {
  const cli = cliOfTool(tool);
  const action = tool.available ? "update" : "install";
  const supported = action === "update" ? tool.update_supported !== false : tool.install_supported !== false;
  if (!supported) {
    return {
      action,
      supported: false,
      reason: t(action === "update" ? "nh.cli.unsupportedUpdate" : "nh.cli.unsupportedInstall"),
      docsUrl: typeof tool.docs_url === "string" && /^https?:\/\//i.test(tool.docs_url) ? tool.docs_url : "",
    };
  }
  let disabledReason = "";
  if (node?.node_status !== "ONLINE") {
    disabledReason = t("nh.cli.disabled.offline");
  } else if (activeNodeCliDiagnostic(node)) {
    disabledReason = t("nh.cli.disabled.inProgress");
  } else {
    const busyAgents = (liveExecutors || [])
      .filter((ex) => (ex.executor_type === cli || (cli === "codebuddy" && _mentions(ex, cli))) && (Number(ex.current_load) > 0 || ex.health === "BUSY"))
      .map((ex) => ex.agent_id);
    if (busyAgents.length) {
      disabledReason = t("nh.cli.disabled.busy", { agents: busyAgents.join(t("common.listSep")) });
    }
  }
  return {
    action,
    supported: true,
    disabled: Boolean(disabledReason),
    disabledReason,
  };
}

function renderCliLoginHtml(node, tool) {
  if (!MANAGED_CLI_SET.has(cliOfTool(tool)) || !tool.available) return "";
  const state = ["logged_in", "logged_out", "unknown"].includes(tool.login_state) ? tool.login_state : "unknown";
  const tone = state === "logged_in" ? "ok" : state === "logged_out" ? "warn" : "";
  const pillStyle = tone ? ` style="color:var(--${tone}-ink);background:var(--${tone}-bg);border-color:var(--${tone}-line)"` : "";
  const badge = `<span class="pill nh-cli-login-pill" data-cli-login-state="${esc(state)}"${pillStyle}>${esc(t(`nh.cli.login.${state}`))}</span>`;
  if (state !== "logged_out") {
    return `<div class="nh-cli-login-row">${badge}</div>`;
  }
  const cmd = String(tool.login_command || "").trim();
  const offline = node?.node_status !== "ONLINE";
  return `<div class="nh-cli-login-box" data-cli-login-state="logged_out">
    <div class="nh-cli-login-row">
      ${badge}
      <button type="button" class="btn btn-secondary btn-xs" data-recheck-cli-login="${esc(tool.executor_type)}" ${offline ? "disabled" : ""}>${esc(t("nh.cli.login.recheckBtn"))}</button>
    </div>
    <div class="muted text-xs">${esc(t("nh.cli.login.hint"))}</div>
    ${
      cmd
        ? `<div class="nh-cli-login-cmd">
            <code class="text-xs">${esc(cmd)}</code>
            <button type="button" class="btn btn-secondary btn-xs" data-copy-login-cmd="${esc(cmd)}">${esc(t("nh.cli.login.copyBtn"))}</button>
          </div>`
        : ""
    }
  </div>`;
}

function renderCliMaintenanceHtml(node, tool, liveExecutors = []) {
  if (!MANAGED_CLI_SET.has(cliOfTool(tool))) return "";
  const state = getCliActionState(node, tool, liveExecutors);
  const diag = latestCliDiagnostic(node, cliOfTool(tool));
  let controlHtml = "";
  if (!state.supported) {
    controlHtml = `<div class="nh-cli-unsupported text-xs muted">
      <span>${esc(state.reason)}</span>
      ${state.docsUrl ? ` <a href="${esc(state.docsUrl)}" target="_blank" rel="noopener noreferrer">${esc(t("nh.cli.officialDocs"))}</a>` : ""}
    </div>`;
  } else {
    const label = state.action === "update" ? t("nh.cli.updateBtn") : t("nh.cli.installBtn");
    controlHtml = `<div class="nh-cli-action-row">
      <button type="button" class="btn btn-secondary btn-xs" data-cli-action="${esc(state.action)}" data-cli-name="${esc(cliOfTool(tool))}" data-cli-command="${esc((state.action === "update" ? tool.update_command : tool.install_command) || "")}" ${state.disabled ? "disabled" : ""} title="${esc(state.disabledReason)}">${esc(label)}</button>
    </div>`;
  }
  return `${controlHtml}${renderCliDiagnosticStatusHtml(diag)}`;
}

function renderDiscoveredToolCard(selectedNode, tool, idx, configured = [], liveExecutors = []) {
  const isManaged = MANAGED_CLI_SET.has(cliOfTool(tool));
  const isEnabled = tool.available && isDiscoveredToolEnabled(tool, tool.recommended_agent_id || "", configured, liveExecutors);
  const toolIcon = typeof agentIconHtml === "function"
    ? agentIconHtml(tool.executor_type, { hint: tool })
    : (typeof agentIconForAgent === "function" ? agentIconForAgent(null, tool) : "");
  const subtitle = tool.available
    ? (tool.version || tool.detail || "")
    : t("nh.cli.notInstalled");
  return `
    <div class="nh-tool-card ${tool.available ? "avail" : "missing"}" data-cli-card="${esc(cliOfTool(tool))}">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
        <strong>${tool.available ? "🟢" : "⚪"} ${toolIcon}${esc(tool.name)}</strong>
        <span class="pill">${esc(tool.executor_type)}</span>
      </div>
      <div class="muted text-xs">${esc(subtitle)}</div>
      ${isManaged ? renderCliLoginHtml(selectedNode, tool) : ""}
      ${isManaged ? renderCliMaintenanceHtml(selectedNode, tool, liveExecutors) : ""}
      ${
        tool.available
          ? `<div style="display:flex;gap:6px;align-items:center;margin-top:4px">
              <input class="input nh-tool-id-input" data-tool-wid="${idx}" value="${esc(tool.recommended_agent_id || "")}" placeholder="${esc(t("nh.customAgentIdPlaceholder"))}" title="${esc(t("nh.customAgentIdTitle"))}" />
              <span data-tool-action="${idx}" style="flex-shrink:0">${renderDiscoveredToolActionHtml(idx, isEnabled)}</span>
            </div>`
          : ""
      }
    </div>
  `;
}

function stopCliDiagnosticPoll() {
  if (appState.nodeHub.cliDiagPollTimer) {
    clearInterval(appState.nodeHub.cliDiagPollTimer);
    appState.nodeHub.cliDiagPollTimer = null;
  }
}

async function pollNodeCliDiagnosticsOnce(nodeId) {
  const res = await apiFetch(`/api/live/nodes/${encodeURIComponent(nodeId)}/diagnostics`);
  const list = res?.diagnostics || [];
  appState.nodeHub.cliDiagnosticsByNode = appState.nodeHub.cliDiagnosticsByNode || {};
  appState.nodeHub.cliDiagnosticsByNode[nodeId] = list;
  const node = (appState.nodeHub.nodes || []).find((n) => n.node_id === nodeId);
  if (node) node.recent_diagnostics = list;
  const hasActive = list.some((d) => CLI_DIAG_KINDS.has(d.kind) && (d.status === "PENDING" || d.status === "RUNNING"));
  if (!hasActive) {
    stopCliDiagnosticPoll();
    await refreshNodeHubData({ silent: true });
    await refreshLiveSnapshot({ silent: true });
  } else if (appState.nodeHub.open && appState.nodeHub.selectedNodeId === nodeId) {
    renderNodeHubModal();
  }
  return list;
}

function startCliDiagnosticPoll(nodeId) {
  stopCliDiagnosticPoll();
  appState.nodeHub.cliDiagPollTimer = setInterval(async () => {
    try {
      await pollNodeCliDiagnosticsOnce(nodeId);
    } catch {
      stopCliDiagnosticPoll();
    }
  }, 1500);
}

async function requestNodeCliAction(nodeId, cli, action, command = "") {
  if (!nodeId || !MANAGED_CLI_SET.has(cli) || (action !== "install" && action !== "update")) return false;
  const actionLabel = action === "update" ? t("nh.cli.actionUpdate") : t("nh.cli.actionInstall");
  const cliLabel = (MANAGED_CLI_PRODUCTS.find((p) => p.executor_type === cli) || {}).name || (cli === "codebuddy" ? "WorkBuddy" : cli);
  // F53: the command runs on the node as the Worker's user, so the operator sees it before it runs.
  if (!confirm(t("nh.cli.confirm", { action: actionLabel, cli: cliLabel, node: nodeId,
    command: command || t("nh.cli.confirmUnknownCommand") }))) return false;
  try {
    const diag = await apiFetch(`/api/live/nodes/${encodeURIComponent(nodeId)}/cli/${encodeURIComponent(cli)}/${action}`, {
      method: "POST",
    });
    const pending = {
      ...diag,
      kind: diag?.kind || (action === "update" ? "update_cli" : "install_cli"),
      status: diag?.status || "PENDING",
      payload: diag?.payload || { cli },
    };
    appState.nodeHub.cliDiagnosticsByNode = appState.nodeHub.cliDiagnosticsByNode || {};
    const prev = appState.nodeHub.cliDiagnosticsByNode[nodeId] || [];
    appState.nodeHub.cliDiagnosticsByNode[nodeId] = [pending, ...prev.filter((d) => d.diag_id !== pending.diag_id)];
    showToast(t("nh.cli.requestedToast", { node: nodeId, action: actionLabel, cli: cliLabel }), "info");
    if (appState.nodeHub.open) renderNodeHubModal();
    startCliDiagnosticPoll(nodeId);
    return true;
  } catch (err) {
    const reason = err.status === 401 || err.status === 403 ? t("nh.cli.authRequired") : (err.message || "");
    showToast(t("nh.cli.refusedToast", { action: actionLabel, cli: cliLabel, reason }), "error");
    await refreshNodeHubData({ silent: true });
    return false;
  }
}

function bindNodeCliButtons(root, nodeId) {
  root.querySelectorAll("[data-cli-action][data-cli-name]").forEach((btn) => {
    btn.addEventListener("click", () => {
      requestNodeCliAction(nodeId, btn.dataset.cliName, btn.dataset.cliAction, btn.dataset.cliCommand || "");
    });
  });
  root.querySelectorAll("[data-copy-login-cmd]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const cmd = btn.dataset.copyLoginCmd;
      if (cmd) copyTextWithToast(cmd, t("nh.cli.login.copyLabel"));
    });
  });
  root.querySelectorAll("[data-recheck-cli-login]").forEach((btn) => {
    btn.addEventListener("click", () => {
      triggerNodeDiagnostic(nodeId, "probe");
    });
  });
}

function renderDiscoveredToolActionHtml(idx, enabled) {
  if (enabled) {
    return `<span class="pill nh-tool-enabled-tag" style="flex-shrink:0" data-tool-enabled="${idx}" aria-disabled="true">${esc(t("nh.toolEnabledTag"))}</span>`;
  }
  return `<button type="button" class="btn btn-secondary btn-xs" style="flex-shrink:0" data-enable-tool="${idx}">${esc(t("nh.toolEnableBtn"))}</button>`;
}

async function openNodeHub(initialTab = null, { nodeId = null, agentId = "" } = {}) {
  appState.nodeHub.open = true;
  const explicitTab = Boolean(initialTab);
  appState.nodeHub.tab = initialTab || defaultNodeHubTab();
  if (nodeId) appState.nodeHub.selectedNodeId = nodeId;
  appState.nodeHub.selectedAgentId = agentId || "";
  document.getElementById("node-hub-modal").classList.remove("hidden");
  renderNodeHubModal();
  const prevTab = appState.nodeHub.tab;
  await refreshNodeHubData({ silent: true });
  if (!explicitTab && appState.nodeHub.open && appState.nodeHub.tab === prevTab) {
    const nextTab = defaultNodeHubTab();
    if (nextTab !== appState.nodeHub.tab) {
      appState.nodeHub.tab = nextTab;
      renderNodeHubModal();
    }
  }
}

function closeNodeHub() {
  appState.nodeHub.open = false;
  forgetUserEdits(document.getElementById("node-hub-body"));
  clearInterval(appState.nodeHub.diagPollTimer);
  appState.nodeHub.diagPollTimer = null;
  stopCliDiagnosticPoll();
  document.getElementById("node-hub-modal").classList.add("hidden");
}

/** B122 ⑧: a pairing command is shown without its one-time token, so a screenshot or recording does not carry it. */
function pairingCommandHtml(pr, kind) {
  const command = String(pr?.commands?.[kind] || "");
  const token = String(pr?.pairing_token || "");
  const shown = token && !appState.nodeHub.pairingRevealed ? command.split(token).join("••••••••") : command;
  return `<pre class="nh-cmd-pre">${esc(shown)}</pre>`;
}

function pairingRevealButtonHtml() {
  const on = Boolean(appState.nodeHub.pairingRevealed);
  return `<button type="button" class="btn btn-ghost btn-xs" data-pair-reveal aria-pressed="${on}">${esc(t(on ? "nh.hideToken" : "nh.showToken"))}</button>`;
}

function bindPairingReveal(root, redraw) {
  root.querySelector("[data-pair-reveal]")?.addEventListener("click", () => {
    appState.nodeHub.pairingRevealed = !appState.nodeHub.pairingRevealed;
    redraw();
  });
}

function copyTextWithToast(text, label = null) {
  const lbl = label ?? t("nh.defaultCopyLabel");
  if (navigator.clipboard?.writeText) {
    navigator.clipboard.writeText(text).then(
      () => showToast(t("nh.copiedToast", { label: lbl }), "success"),
      () => showToast(t("nh.copyFailedToast"), "warn")
    );
  } else {
    showToast(t("nh.copyManualToast"), "info");
  }
}

function renderNodeEnvProbeCard(node) {
  const probe = node.env_probe;
  const tone = { ok: "ok", warn: "warn", fail: "danger" }[probe?.status];
  return `<div class="info-card">
    <div class="action-row" style="justify-content:space-between">
      <span class="pill" ${tone ? `style="color:var(--${tone}-ink);background:var(--${tone}-bg);border-color:var(--${tone}-line)"` : ""}
        title="${esc(probe?.checked_at || "")}">${esc(t(`nh.envProbe.${tone ? probe.status : "pending"}`))}</span>
      <button type="button" class="btn btn-secondary btn-xs" data-env-probe-node="${esc(node.node_id)}" ${node.node_status !== "ONLINE" ? "disabled" : ""}>${esc(t("nh.envProbe.recheck"))}</button>
    </div>
    ${(probe?.issues || []).map(({ name, severity, detail }) => `
      <div class="text-xs" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--${severity === "warn" ? "warn" : "danger"}-ink)" title="${esc(detail)}">
        <strong>${esc(name)}</strong> · ${esc(detail)}
      </div>`).join("")}
  </div>`;
}

function bindNodeEnvProbeButtons(root) {
  root.querySelectorAll("[data-env-probe-node]").forEach((btn) => {
    btn.addEventListener("mousedown", (e) => e.stopPropagation());
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      triggerNodeDiagnostic(btn.dataset.envProbeNode, "probe_node_env");
    });
  });
}

async function triggerNodeDiagnostic(nodeId, kind, agentId = "") {
  if (!nodeId) {
    showToast(t("nh.selectOnlineNodeWarn"), "warn");
    return;
  }
  try {
    const res = await apiFetch(`/api/live/nodes/${encodeURIComponent(nodeId)}/diagnostics`, {
      method: "POST",
      body: JSON.stringify({ kind, agent_id: agentId || null }),
    });
    appState.nodeHub.activeDiag = res;
    showToast(t("nh.diagDispatchedToast", { kind, id: res.diag_id }), "info");
    if (appState.nodeHub.open) renderNodeHubModal();
    if (appState.selection?.type === "card") renderInspector();

    clearInterval(appState.nodeHub.diagPollTimer);
    let ticks = 0;
    appState.nodeHub.diagPollTimer = setInterval(async () => {
      ticks += 1;
      try {
        const latest = await apiFetch(`/api/live/diagnostics/${encodeURIComponent(res.diag_id)}`);
        appState.nodeHub.activeDiag = latest;
        if (appState.nodeHub.open) renderNodeHubModal();
        if (appState.selection?.type === "card") renderInspector();
        if (latest.status === "PASSED" || latest.status === "FAILED" || ticks >= 45) {
          clearInterval(appState.nodeHub.diagPollTimer);
          appState.nodeHub.diagPollTimer = null;
          await refreshNodeHubData({ silent: true });
          await refreshLiveSnapshot({ silent: true });
          if (latest.status === "PASSED") {
            showToast(t("nh.diagPassedToast", { summary: latest.result?.summary || kind }), "success");
          } else if (latest.status === "FAILED") {
            showToast(t("nh.diagFailedToast", { summary: latest.result?.summary || kind }), "warn");
          }
        }
      } catch {
        clearInterval(appState.nodeHub.diagPollTimer);
        appState.nodeHub.diagPollTimer = null;
      }
    }, 650);
  } catch (err) {
    showToast(t("nh.diagDispatchFailed", { message: err.message }), "error");
  }
}

function renderDiagnosticResultCard(diag) {
  if (!diag) return `<div class="muted text-xs">${esc(t("nh.diagEmptyHint"))}</div>`;
  const stIcon = diag.status === "PASSED" ? "✅" : diag.status === "FAILED" ? "🔴" : "⏳";
  const checks = diag.result?.checks || [];
  const diagStatusLabel =
    {
      PASSED: t("nh.diagStatus.PASSED"),
      FAILED: t("nh.diagStatus.FAILED"),
      PENDING: t("nh.diagStatus.PENDING"),
      RUNNING: t("nh.diagStatus.RUNNING"),
    }[diag.status] || diag.status;
  return `
    <div class="nh-diag-card">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px">
        <strong title="${esc(diag.status)}">${stIcon} ${esc(diag.kind)} · ${esc(diagStatusLabel)}</strong>
        <span class="muted text-xs">${esc(diag.diag_id)} · ${esc(diag.node_id)}${diag.agent_id ? ` / ${esc(diag.agent_id)}` : ""}</span>
      </div>
      <div class="muted text-xs">${esc(diag.result?.summary || t("nh.diagWaitingSummary"))}</div>
      ${
        checks.length
          ? `<div class="node-pills">
              ${checks
                .map(
                  (c) =>
                    `<span class="pill" title="${esc(c.detail || "")}">${c.warning ? "⚠️" : c.passed ? "✅" : "❌"} ${esc([c.scope, c.agent_id, c.name].filter(Boolean).join("."))}: ${esc((c.detail || "").slice(0, 60))}</span>`
                )
                .join("")}
            </div>`
          : ""
      }
      ${
        diag.result?.registered_command
          ? `<div class="text-xs" style="margin-top:6px">${esc(t("nh.diagRegisteredCmd", { loc: diag.result.config_location || "" }))}</div>
             <pre class="live-verify-log">${esc(diag.result.registered_command)}</pre>`
          : ""
      }
      ${diag.result?.output_log ? `<pre class="live-verify-log">${esc(diag.result.output_log)}</pre>` : ""}
    </div>
  `;
}

function renderNodeHubModal() {
  const bodyEl = document.getElementById("node-hub-body");
  if (!bodyEl) return;
  // Live polling re-renders this modal; keep what the user is typing (e.g. a renamed Agent ID).
  trackUserEdits(bodyEl);
  const edits = captureEditedFields(bodyEl);
  renderNodeHubBody(bodyEl);
  restoreEditedFields(bodyEl, edits);
  // Each row was drawn for the recommended ID; "+ Enable" or "Enabled" must follow the ID the user typed (B122).
  bodyEl.querySelectorAll("[data-tool-wid][data-user-edited]").forEach((inp) => inp.dispatchEvent(new Event("input")));
}

function renderNodeHubBody(bodyEl) {
  const tab = appState.nodeHub.tab;
  document.getElementById("nh-tab-pair").classList.toggle("active", tab === "pair");
  document.getElementById("nh-tab-executors").classList.toggle("active", tab === "executors");
  document.getElementById("nh-tab-debug").classList.toggle("active", tab === "debug");

  const nodes = appState.nodeHub.nodes || [];
  const selectedNode = nodes.find((n) => n.node_id === appState.nodeHub.selectedNodeId) || nodes[0] || null;
  if (selectedNode) appState.nodeHub.selectedNodeId = selectedNode.node_id;

  if (tab === "pair") {
    const pr = appState.nodeHub.pairingResult;
    bodyEl.innerHTML = `
      <div class="info-card">
        <div class="form-label">${esc(t("nh.pairCardTitle"))}</div>
        <div class="nh-grid-2" style="margin-top:8px">
          <div class="form-group">
            <label class="form-label">${esc(t("nh.pairNodeNameLabel"))}</label>
            <input id="nh-pair-node-id" class="input" placeholder="${esc(t("nh.pairNodeNamePlaceholder"))}" />
          </div>
          <div class="form-group">
            <label class="form-label">${esc(t("nh.pairNetModeLabel"))}</label>
            <select id="nh-pair-net-mode" class="select">
              <option value="local" ${appState.nodeHub.networkMode === "local" ? "selected" : ""}>${esc(t("nh.netMode.local"))}</option>
              <option value="lan" ${appState.nodeHub.networkMode === "lan" ? "selected" : ""}>${esc(t("nh.netMode.lan"))}</option>
              <option value="tailscale" ${appState.nodeHub.networkMode === "tailscale" ? "selected" : ""}>${esc(t("nh.netMode.tailscale"))}</option>
              <option value="public_https" ${appState.nodeHub.networkMode === "public_https" ? "selected" : ""}>${esc(t("nh.netMode.public_https"))}</option>
            </select>
          </div>
        </div>
        <div class="form-group" style="margin-top:8px">
          <label class="form-label">${esc(t("nh.pairBrokerUrlLabel"))}</label>
          <input id="nh-pair-broker-url" class="input" value="${esc(appState.live.brokerUrl || window.location.origin)}" />
        </div>
        <div class="action-row" style="margin-top:10px">
          <button id="btn-nh-gen-pair" class="btn btn-primary btn-sm">${esc(t("nh.genPairCmdBtn"))}</button>
          <span class="muted text-xs">${esc(t("nh.connectedNodesCount", { count: nodes.length }))}</span>
        </div>
      </div>

      ${
        pr
          ? `<div class="info-card">
              <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px">
                <span class="pill" style="border-color:var(--ok-line);background:var(--ok-bg);color:var(--ok-ink)">${esc(t("nh.tokenIssuedPill"))}</span>
                ${pairingRevealButtonHtml()}
              </div>
              <div style="display:flex;flex-direction:column;gap:8px">
                <div class="nh-cmd-box">
                  <div class="nh-cmd-head"><span>Windows (PowerShell)</span><button class="btn btn-secondary btn-xs" data-copy-cmd="powershell">${esc(t("inspInfra.copy"))}</button></div>
                  ${pairingCommandHtml(pr, "powershell")}
                </div>
                <div class="nh-cmd-box">
                  <div class="nh-cmd-head"><span>${esc(t("nh.linuxCmdHead"))}</span><button class="btn btn-secondary btn-xs" data-copy-cmd="bash">${esc(t("inspInfra.copy"))}</button></div>
                  ${pairingCommandHtml(pr, "bash")}
                </div>
              </div>
            </div>`
          : ""
      }
    `;

    document.getElementById("btn-nh-gen-pair").addEventListener("click", async () => {
      try {
        const res = await apiFetch("/api/live/nodes/pairing-tokens", {
          method: "POST",
          body: JSON.stringify({
            suggested_node_id: document.getElementById("nh-pair-node-id").value.trim() || null,
            network_mode: document.getElementById("nh-pair-net-mode").value,
            broker_url: document.getElementById("nh-pair-broker-url").value.trim() || null,
          }),
        });
        appState.nodeHub.pairingResult = res;
        appState.nodeHub.pairingRevealed = false;
        renderNodeHubModal();
        showToast(t("nh.pairGeneratedToast"), "success");
      } catch (err) {
        showToast(t("nh.pairIssueFailedToast", { message: err.message }), "error");
      }
    });

    bindPairingReveal(bodyEl, renderNodeHubModal);
    bodyEl.querySelectorAll("[data-copy-cmd]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const cmd = appState.nodeHub.pairingResult?.commands?.[btn.dataset.copyCmd];
        if (cmd) copyTextWithToast(cmd, t("nh.copyCmdLabel", { kind: btn.dataset.copyCmd }));
      });
    });
    return;
  }

  if (tab === "executors") {
    if (!selectedNode) {
      bodyEl.innerHTML = `<div class="muted text-xs">${t("nh.noOnlineNodesHtml")}</div>`;
      return;
    }
    const scanned = selectedNode.discovered_tools || [];
    const discovered = buildNodeHubToolList(selectedNode);
    const liveExecutors = selectedNode.executors || [];
    const configured = selectedNode.configured_executors || [];
    const configuredIds = new Set(configured.map((ex) => ex.agent_id));
    const executors = [...configured, ...liveExecutors.filter((ex) => !configuredIds.has(ex.agent_id))];

    bodyEl.innerHTML = `
      <div class="form-row">
        <div class="form-group">
          <label class="form-label">${esc(t("nh.selectNodeLabel"))}</label>
          <select id="nh-sel-node" class="select">
            ${nodes
              .map(
                (n) =>
                  `<option value="${esc(n.node_id)}" ${n.node_id === selectedNode.node_id ? "selected" : ""}>${esc(n.node_id)} (${esc(n.host_os)} · ${esc(nodeStatusText(n.node_status))})</option>`
              )
              .join("")}
          </select>
        </div>
        <div class="form-group">
          <label class="form-label">${esc(t("nh.nodeStatusOverview"))}</label>
          <div class="node-pills">
            <span class="pill">${esc(t("infra.modePill", { mode: selectedNode.network_mode || "local" }))}</span>
            <span class="pill">${esc(t("nh.runningAgentsPill", { count: liveExecutors.length }))}</span>
            <span class="pill">${esc(t("nh.uiManagedPill", { count: configured.length }))}</span>
            ${nodeVersionPillHtml(selectedNode)}
          </div>
        </div>
      </div>
      ${renderNodeUpgradeCard(selectedNode)}

      <div class="info-card">
        <div class="form-label">${esc(t("nh.discoveredToolsTitle"))}</div>
        <div class="nh-tool-grid" style="margin-top:8px">
          ${
            discovered.length === 0
              ? `<div class="muted text-xs">${esc(
                  scanned.length === 0 ? t("nh.waitingScan") : t("nh.noInstalledCli")
                )}</div>`
              : discovered
                  .map((tool, idx) => renderDiscoveredToolCard(selectedNode, tool, idx, configured, liveExecutors))
                  .join("")
          }
        </div>
      </div>

      <div class="info-card">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
          <span class="form-label">${esc(t("nh.loadedAgentsTitle"))}</span>
          <button id="btn-nh-refresh-all-quotas" type="button" class="btn btn-secondary btn-xs" ${refreshAllQuotasInFlight ? "disabled" : ""}>${esc(t("nh.refreshAllQuotas.button"))}</button>
        </div>
        ${
          executors.length === 0
            ? `<div class="muted text-xs">${esc(t("nh.noAgents"))}</div>`
            : executors
                .map((ex) => {
                  const live = liveExecutors.find((l) => l.agent_id === ex.agent_id);
                  const health = live?.health || "PENDING_SYNC";
                  const exType =
                    (live?.executor_type && live.executor_type !== "custom" ? live.executor_type : ex.executor_type) ||
                    live?.executor_type ||
                    "custom";
                  const effort = effectiveEffort(exType, ex.reasoning_effort ?? live?.reasoning_effort, acpEffortLevels(live && { ...live, node_id: selectedNode.node_id }));
                  const onCanvas = isWorkerPlacedOnCanvas(ex.agent_id);
                  const exIcon = typeof agentIconForAgent === "function" ? agentIconForAgent(ex, live) : "";
                  return `
                    <div class="history-item">
                      <div style="min-width:0">
                        <div style="font-weight:600;font-size:12px">
                          ${exIcon}${esc(ex.agent_id)}
                          ${(() => {
                            const others = nodesSharingAgentId(selectedNode.node_id, ex.agent_id);
                            return others.length
                              ? `<span class="pill" style="color:var(--warn-ink);border-color:var(--warn-line);background:var(--warn-bg)" title="${esc(t("nh.dupNameTitle"))}">${esc(t("nh.dupNamePill", { nodes: others.join(t("common.listSep")) }))}</span>`
                              : "";
                          })()}
                          <span class="pill tag-status-${esc(HEALTH_META[health]?.cls || "UNKNOWN")}" title="${esc(health)}">${esc(exType)} · ${esc(healthText(health))}</span>
                          ${typeof renderExecutorQuotaPill === "function" ? renderExecutorQuotaPill(live) : ""}
                          ${live?.cli_version ? `<span class="muted text-xs">${esc(live.cli_version)}</span>` : ""}
                          ${ex.paused_reason ? `<span class="pill tag-status-FAULT">${esc(t("nh.executorPaused", { reason: ex.paused_reason }))}</span>` : ""}
                          ${
                            ex.model_hint || live?.model_hint || effort
                              ? `<span class="pill" style="color:var(--ink2)">⚡ ${esc(ex.model_hint || live?.model_hint || "default")}${
                                  effort ? ` · ${esc(effort)}` : ""
                                }</span>`
                              : ""
                          }
                          <span class="muted text-xs">${esc(t("nh.concurrencyMeta", { load: live?.current_load ?? 0, max: ex.max_concurrency || 1 }))}</span>
                        </div>
                        <div class="muted text-xs">${esc(live?.health_detail || ex.command_template || (ex.command || []).join(" ") || ex.binary || "")}</div>
                      </div>
                      <div style="display:flex;gap:6px;flex-shrink:0">
                        <button class="btn ${onCanvas ? "btn-ghost" : "btn-primary"} btn-xs" data-place-ex="${esc(ex.agent_id)}">${esc(onCanvas ? t("nh.locateOnCanvas") : t("nh.placeOnCanvas"))}</button>
                        <button class="btn btn-secondary btn-xs" data-rename-ex="${esc(ex.agent_id)}">${esc(t("nh.renameBtn"))}</button>
                        <button class="btn btn-secondary btn-xs" data-debug-ex="${esc(ex.agent_id)}">${esc(t("nh.debugBtn"))}</button>
                        <button class="btn btn-danger btn-xs" data-del-ex="${esc(ex.agent_id)}">${esc(t("nh.removeBtn"))}</button>
                      </div>
                    </div>
                  `;
                })
                .join("")
        }
      </div>

      <details id="nh-custom-cli" class="info-card" ${appState.nodeHub.customCliOpen ? "open" : ""}>
        <summary class="form-label" style="cursor:pointer">${esc(t("nh.customCliSummary"))}</summary>
        <div class="muted text-xs" style="margin-top:6px">
          ${esc(t("nh.customCliDesc"))}
        </div>
        <div class="nh-grid-2" style="margin-top:8px">
          <div class="form-group">
            <label class="form-label">Agent ID</label>
            <input id="nh-ex-id" class="input" placeholder="${esc(t("nh.customIdPlaceholder"))}" />
          </div>
          <div class="form-group">
            <label class="form-label">${esc(t("nh.customBinLabel"))}</label>
            <input id="nh-ex-bin" class="input" placeholder="${esc(t("nh.customBinPlaceholder"))}" />
          </div>
        </div>
        <div class="form-group" style="margin-top:8px">
          <label class="form-label">${esc(t("nh.customTplLabel"))}</label>
          <input id="nh-ex-tpl" class="input" placeholder="${esc(t("nh.customTplPlaceholder"))}" />
        </div>
        <label class="muted text-xs" style="display:flex;gap:6px;align-items:center;margin-top:8px">
          <input id="nh-ex-acp" type="checkbox" />
          <span>${esc(t("nh.customAcpLabel"))}</span>
        </label>
        <div class="action-row" style="margin-top:8px">
          <button id="btn-nh-save-ex" class="btn btn-primary btn-sm">${esc(t("nh.addToNodeBtn", { node: selectedNode.node_id }))}</button>
        </div>
      </details>
    `;

    document.getElementById("btn-nh-refresh-all-quotas")?.addEventListener("click", refreshAllNodeQuotas);
    document.getElementById("nh-sel-node").addEventListener("change", (e) => {
      appState.nodeHub.selectedNodeId = e.target.value;
      stopCliDiagnosticPoll();
      // IDs typed into the discovered tools belong to the previous node's rows.
      bodyEl.querySelectorAll("[data-tool-wid][data-user-edited]").forEach((inp) => delete inp.dataset.userEdited);
      renderNodeHubModal();
    });

    const bindEnableToolButton = (btn) => {
      if (!btn) return;
      btn.addEventListener("click", async () => {
        const idx = Number(btn.dataset.enableTool);
        const tool = discovered[idx];
        if (!tool) return;
        const inputEl = bodyEl.querySelector(`[data-tool-wid="${idx}"]`);
        const customWid = (inputEl?.value || tool.recommended_agent_id || "").trim().toLowerCase();
        if (!/^[a-z0-9][a-z0-9_-]{1,31}$/.test(customWid)) {
          showToast(t("nh.invalidAgentIdStrict"), "warn");
          return;
        }
        const heldType = agentIdTypeConflict(customWid, tool.executor_type, configured, liveExecutors);
        if (heldType) {
          showToast(t("nh.agentIdTakenOtherType", { id: customWid, type: heldType }), "warn");
          return;
        }
        const exPayload = {
          agent_id: customWid,
          name: tool.name,
          executor_type: tool.executor_type,
          adapter_mode: tool.adapter_mode || "cli_exec",
          binary: tool.binary || (tool.executor_type === "claude_code" ? "claude" : tool.executor_type),
          command_template: tool.command_template || undefined,
          command: tool.command || undefined,
          max_concurrency: tool.executor_type === "mock" ? 2 : 1,
          enabled: true,
        };
        try {
          await apiFetch(`/api/live/nodes/${encodeURIComponent(selectedNode.node_id)}/executors`, {
            method: "POST",
            body: JSON.stringify(exPayload),
          });
          await addLiveExecutorToCanvas(exPayload, selectedNode, { closeModal: false });
          await refreshNodeHubData({ silent: true });
          await refreshLiveSnapshot({ silent: true });
        } catch (err) {
          showToast(t("nh.enableFailed", { message: err.message }), "error");
        }
      });
    };

    bodyEl.querySelectorAll("[data-enable-tool]").forEach(bindEnableToolButton);
    bindNodeUpgradeButtons(bodyEl);
    bindNodeCliButtons(bodyEl, selectedNode.node_id);
    if (appState.nodeHub.open && activeNodeCliDiagnostic(selectedNode) && !appState.nodeHub.cliDiagPollTimer) {
      startCliDiagnosticPoll(selectedNode.node_id);
    }

    bodyEl.querySelectorAll("[data-tool-wid]").forEach((inp) => {
      inp.addEventListener("input", () => {
        const idx = Number(inp.dataset.toolWid);
        const tool = discovered[idx];
        const slot = bodyEl.querySelector(`[data-tool-action="${idx}"]`);
        if (!tool || !slot) return;
        const enabled = isDiscoveredToolEnabled(tool, inp.value, configured, liveExecutors);
        slot.innerHTML = renderDiscoveredToolActionHtml(idx, enabled);
        bindEnableToolButton(slot.querySelector("[data-enable-tool]"));
      });
    });

    bodyEl.querySelectorAll("[data-rename-ex]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const oldWid = btn.dataset.renameEx;
        const ex =
          (configured.length ? configured : liveExecutors).find((x) => x.agent_id === oldWid) ||
          liveExecutors.find((x) => x.agent_id === oldWid);
        if (!ex) return;
        const nextRaw = prompt(t("nh.renamePrompt", { id: oldWid }), oldWid);
        if (!nextRaw) return;
        const newWid = nextRaw.trim().toLowerCase();
        if (newWid === oldWid) return;
        if (!/^[a-z0-9][a-z0-9_-]{1,31}$/.test(newWid)) {
          showToast(t("nh.renameInvalid"), "warn");
          return;
        }
        // A rename onto any executor's ID, of whatever type, would overwrite that executor.
        const held = [...configured, ...liveExecutors].find((x) => x.agent_id === newWid);
        if (held) {
          showToast(t("nh.agentIdTakenOtherType", { id: newWid, type: held.executor_type || "?" }), "warn");
          return;
        }
        try {
          await apiFetch(`/api/live/nodes/${encodeURIComponent(selectedNode.node_id)}/executors`, {
            method: "POST",
            body: JSON.stringify({
              ...ex,
              agent_id: newWid,
              enabled: true,
            }),
          });
          await apiFetch(
            `/api/live/nodes/${encodeURIComponent(selectedNode.node_id)}/executors/${encodeURIComponent(oldWid)}`,
            { method: "DELETE" }
          );
          // Sync rename in Studio inventory & active canvas if previously placed
          const invAgent = (appState.data?.inventory?.agents || []).find((a) => a.id === oldWid);
          if (invAgent) {
            invAgent.id = newWid;
            invAgent.name = invAgent.name.replace(oldWid, newWid);
            if (invAgent.connector?.endpoint) {
              invAgent.connector.endpoint = invAgent.connector.endpoint.replace(oldWid, newWid);
            }
            for (const c of appState.data.canvases || []) {
              for (const card of c.cards || []) {
                if (card.entity_id === oldWid) card.entity_id = newWid;
              }
              for (const e of c.edges || []) {
                if (e.source === oldWid) e.source = newWid;
                if (e.target === oldWid) e.target = newWid;
              }
            }
            if (appState.selection?.type === "card" && appState.selection.id === oldWid) {
              appState.selection.id = newWid;
            }
            await saveNow();
          }
          showToast(t("nh.renamedToast", { oldId: oldWid, newId: newWid }), "success");
          await refreshNodeHubData({ silent: true });
          await refreshLiveSnapshot({ silent: true });
        } catch (err) {
          showToast(t("nh.renameFailed", { message: err.message }), "error");
        }
      });
    });

    bodyEl.querySelectorAll("[data-place-ex]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const wid = btn.dataset.placeEx;
        const ex =
          (configured.length ? configured : liveExecutors).find((x) => x.agent_id === wid) ||
          liveExecutors.find((x) => x.agent_id === wid);
        if (!ex) return;
        await addLiveExecutorToCanvas(ex, selectedNode, { closeModal: true });
      });
    });

    bodyEl.querySelectorAll("[data-debug-ex]").forEach((btn) => {
      btn.addEventListener("click", () => {
        appState.nodeHub.selectedAgentId = btn.dataset.debugEx;
        appState.nodeHub.tab = "debug";
        renderNodeHubModal();
      });
    });

    bodyEl.querySelectorAll("[data-del-ex]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const wid = btn.dataset.delEx;
        try {
          await apiFetch(
            `/api/live/nodes/${encodeURIComponent(selectedNode.node_id)}/executors/${encodeURIComponent(wid)}`,
            { method: "DELETE" }
          );
          showToast(t("nh.removedAgentToast", { id: wid }), "success");
          await refreshNodeHubData({ silent: true });
          await refreshLiveSnapshot({ silent: true });
        } catch (err) {
          showToast(t("nh.removeFailed", { message: err.message }), "error");
        }
      });
    });

    document.getElementById("nh-custom-cli").addEventListener("toggle", (e) => {
      appState.nodeHub.customCliOpen = e.target.open;
    });

    document.getElementById("btn-nh-save-ex").addEventListener("click", async () => {
      const wid = document.getElementById("nh-ex-id").value.trim().toLowerCase();
      const bin = document.getElementById("nh-ex-bin").value.trim();
      const tpl = document.getElementById("nh-ex-tpl").value.trim();
      if (!/^[a-z0-9][a-z0-9_-]{1,31}$/.test(wid)) {
        showToast(t("nh.invalidAgentIdStrict"), "warn");
        return;
      }
      if (!tpl) {
        showToast(t("nh.tplRequired"), "warn");
        return;
      }
      const isAcp = document.getElementById("nh-ex-acp").checked;
      const heldType = agentIdTypeConflict(wid, isAcp ? "acp" : "custom", configured, liveExecutors);
      if (heldType) {
        showToast(t("nh.agentIdTakenOtherType", { id: wid, type: heldType }), "warn");
        return;
      }
      const exPayload = {
        agent_id: wid,
        executor_type: isAcp ? "acp" : "custom",
        binary: bin || tpl.split(/\s+/)[0],
        // An ACP agent is started as is and spoken to over its stdio: a launch command, not a template.
        ...(isAcp ? { command: tpl.split(/\s+/) } : { command_template: tpl }),
        max_concurrency: 1,
        enabled: true,
      };
      try {
        await apiFetch(`/api/live/nodes/${encodeURIComponent(selectedNode.node_id)}/executors`, {
          method: "POST",
          body: JSON.stringify(exPayload),
        });
        await addLiveExecutorToCanvas(exPayload, selectedNode, { closeModal: false });
        await refreshNodeHubData({ silent: true });
        await refreshLiveSnapshot({ silent: true });
      } catch (err) {
        showToast(t("core.saveFailed", { message: err.message }), "error");
      }
    });
    return;
  }

  // Tab 3: Live Node Debugger & Smoke Verifier
  if (!selectedNode) {
    bodyEl.innerHTML = `${renderStudioChecksHtml()}<div class="muted text-xs">${esc(t("nh.noPairedNodes"))}</div>`;
    bindStudioChecks();
    return;
  }
  const exList = selectedNode.executors || [];
  const activeDiag = appState.nodeHub.activeDiag || (selectedNode.recent_diagnostics || [])[0] || null;

  bodyEl.innerHTML = `
    ${renderStudioChecksHtml()}
    ${renderNodeEnvProbeCard(selectedNode)}
    <div class="nh-grid-2">
      <div class="form-group">
        <label class="form-label">${esc(t("nh.targetNodeLabel"))}</label>
        <select id="nh-dbg-node" class="select">
          ${nodes
            .map(
              (n) =>
                `<option value="${esc(n.node_id)}" ${n.node_id === selectedNode.node_id ? "selected" : ""}>${esc(n.node_id)} (${esc(nodeStatusText(n.node_status))})</option>`
            )
            .join("")}
        </select>
      </div>
      <div class="form-group">
        <label class="form-label">${esc(t("nh.targetAgentLabel"))}</label>
        <select id="nh-dbg-worker" class="select">
          <option value="">${esc(t("nh.allLoadedAgents"))}</option>
          ${exList
            .map(
              (ex) =>
                `<option value="${esc(ex.agent_id)}" ${ex.agent_id === appState.nodeHub.selectedAgentId ? "selected" : ""}>${esc(ex.agent_id)} (${esc(ex.executor_type)} · ${esc(healthText(ex.health))})</option>`
            )
            .join("")}
        </select>
      </div>
    </div>

    <div class="action-row">
      <button id="btn-diag-ping" class="btn btn-secondary btn-sm">${esc(t("nh.diagPingBtn"))}</button>
      <button id="btn-diag-probe" class="btn btn-secondary btn-sm">${esc(t("nh.diagProbeBtn"))}</button>
      <button id="btn-diag-smoke" class="btn btn-primary btn-sm">${esc(t("nh.diagSmokeBtn"))}</button>
    </div>

    <div>
      <div class="form-label" style="margin-bottom:6px">${esc(t("nh.latestDiagOutput"))}</div>
      ${renderDiagnosticResultCard(activeDiag)}
    </div>

    ${
      (selectedNode.recent_diagnostics || []).length > 1
        ? `<div class="info-card">
            <div class="form-label">${esc(t("nh.diagHistoryTitle"))}</div>
            ${selectedNode.recent_diagnostics
              .slice(0, 6)
              .map(
                (d) => `
              <div class="history-item">
                <div class="text-xs">
                  <strong>${d.status === "PASSED" ? "✅" : d.status === "FAILED" ? "🔴" : "⏳"} ${esc(d.kind)}</strong>
                  <span class="muted">${esc(d.result?.summary || d.status)} · ${esc(d.created_at)}</span>
                </div>
                <button class="btn btn-ghost btn-xs" data-view-diag="${esc(d.diag_id)}">${esc(t("nh.viewLogBtn"))}</button>
              </div>
            `
              )
              .join("")}
          </div>`
        : ""
    }
  `;

  bindStudioChecks();
  bindNodeEnvProbeButtons(bodyEl);
  document.getElementById("nh-dbg-node").addEventListener("change", (e) => {
    appState.nodeHub.selectedNodeId = e.target.value;
    appState.nodeHub.activeDiag = null;
    renderNodeHubModal();
  });
  document.getElementById("nh-dbg-worker").addEventListener("change", (e) => {
    appState.nodeHub.selectedAgentId = e.target.value;
  });
  document.getElementById("btn-diag-ping").addEventListener("click", () =>
    triggerNodeDiagnostic(selectedNode.node_id, "ping", appState.nodeHub.selectedAgentId)
  );
  document.getElementById("btn-diag-probe").addEventListener("click", () =>
    triggerNodeDiagnostic(selectedNode.node_id, "probe", appState.nodeHub.selectedAgentId)
  );
  document.getElementById("btn-diag-smoke").addEventListener("click", () =>
    triggerNodeDiagnostic(selectedNode.node_id, "smoke_test", appState.nodeHub.selectedAgentId)
  );
  bodyEl.querySelectorAll("[data-view-diag]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const found = (selectedNode.recent_diagnostics || []).find((d) => d.diag_id === btn.dataset.viewDiag);
      if (found) {
        appState.nodeHub.activeDiag = found;
        renderNodeHubModal();
      }
    });
  });
}
