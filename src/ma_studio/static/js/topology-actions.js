/* Topology Studio · Studio checks, permissions, export, clear. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Studio-side checks, policy and topology file actions ---------------- */

async function runStudioNetworkCheck() {
  const checks = (appState.nodeHub.studioChecks ||= {});
  checks.network = { running: true };
  renderNodeHubModal();
  try {
    const res = await apiFetch("/api/network/health");
    checks.network = { ok: Boolean(res.public_route_preserved), res, at: new Date().toISOString() };
  } catch (err) {
    checks.network = { error: err.message, at: new Date().toISOString() };
  }
  renderNodeHubModal();
}

async function runProbeAllAgents() {
  const checks = (appState.nodeHub.studioChecks ||= {});
  checks.probe = { running: true };
  renderNodeHubModal();
  try {
    await saveNow();
    const res = await apiFetch("/api/probe-all", { method: "POST" });
    appState.data = res.state;
    checks.probe = { results: res.results || [], at: new Date().toISOString() };
    renderAll();
  } catch (err) {
    checks.probe = { error: err.message, at: new Date().toISOString() };
  }
  renderNodeHubModal();
}

function renderStudioChecksHtml() {
  const checks = appState.nodeHub.studioChecks || {};
  const net = checks.network;
  const probe = checks.probe;
  const netLine = !net
    ? esc(t("topo.notRun"))
    : net.running
    ? esc(t("topo.checking"))
    : net.error
    ? esc(t("topo.failed", { error: net.error }))
    : `${esc(net.ok ? t("topo.publicRouteOk") : t("topo.publicRouteAbnormal"))} · ${esc(net.res.link_mode || "")} · RTT ${esc(String(net.res.rtt_ms ?? t("common.unknown")))} ms`;
  const probeLine = !probe
    ? esc(t("topo.notRun"))
    : probe.running
    ? esc(t("topo.probing"))
    : probe.error
    ? esc(t("topo.failed", { error: probe.error }))
    : probe.results
        .map((r) => `<div><span class="status-dot status-${esc(r.state || "UNKNOWN")}"></span> ${esc(r.agent_id || r.id || "")} · ${esc(r.detail || r.state || "")}</div>`)
        .join("") || esc(t("topo.noAgentCards"));
  return `
    <div class="info-card">
      <div class="form-label">${esc(t("topo.studioChecksTitle"))}</div>
      <div class="action-row" style="margin-top:6px">
        <button id="btn-studio-net-check" class="btn btn-secondary btn-sm">${esc(t("topo.netCheckBtn"))}</button>
        <button id="btn-studio-probe-all" class="btn btn-secondary btn-sm">${esc(t("topo.probeAllBtn"))}</button>
      </div>
      <div class="text-xs" style="margin-top:6px;line-height:1.7">
        <div><strong>${esc(t("topo.networkLabel"))}</strong>${netLine}</div>
        <div><strong>${esc(t("topo.agentProbeLabel"))}</strong>${probeLine}</div>
      </div>
    </div>
  `;
}

function bindStudioChecks() {
  document.getElementById("btn-studio-net-check")?.addEventListener("click", runStudioNetworkCheck);
  document.getElementById("btn-studio-probe-all")?.addEventListener("click", runProbeAllAgents);
}

async function republishPolicies() {
  try {
    await saveNow();
    const res = await apiFetch("/api/policy/publish", {
      method: "POST",
      body: JSON.stringify({ canvas_id: getActiveCanvas().id }),
    });
    const count = Object.keys(res.policy?.agent_access || {}).length;
    const warnings = res.policy?.warnings || [];
    const message = res.published
      ? t("topo.policyPublished", { count })
      : t("topo.policyUnchanged", { count });
    showToast(
      warnings.length ? t("topo.policyWarnings", { message, warnings: warnings.join(t("common.semicolonSep")) }) : message,
      warnings.length ? "warn" : "success"
    );
  } catch (err) {
    showToast(t("topo.policyFailed", { message: err.message }), "error");
  }
}

function exportTopology() {
  const copy = { ...appState.data };
  delete copy._computed;
  const blob = new Blob([JSON.stringify(copy, null, 2)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "multi-agent-topology.json";
  a.click();
  showToast(t("topo.exported"), "success");
}

async function clearTopology() {
  const cards = appState.data.canvases.reduce((n, c) => n + c.cards.length, 0);
  const projects = [...new Set(appState.data.inventory.projects.map((d) => d.project_id).filter(Boolean))];
  const lines = [
    t("topo.clearConfirmLine1", { canvases: appState.data.canvases.length, cards }),
    projects.length
      ? t("topo.clearConfirmLine2", { projects: projects.join(t("common.listSep")) })
      : "",
    t("topo.clearConfirmLine3"),
  ];
  if (!confirm(lines.filter(Boolean).join("\n\n"))) return;
  try {
    appState.data = await apiFetch("/api/reset-empty", { method: "POST" });
    if (localizeUntouchedCanvasName(appState.data)) scheduleSave();
    appState.selection = null;
    appState.focusedRunId = null;
    await refreshLiveSnapshot({ silent: true });
    renderAll({ forceInspector: true });
    showToast(t("topo.cleared"), "success");
  } catch (err) {
    showToast(t("topo.clearFailed", { message: err.message }), "error");
  }
}
