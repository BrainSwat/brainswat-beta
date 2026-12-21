/* Topology Studio · Inspector for 全局设施 cards and pairing edges. Classic script sharing the global scope; load order is set in index.html. */

function renderInfraOverviewInspector(titleEl, bodyEl) {
  const model = buildInfraGraphModel();
  titleEl.textContent = t("canvas.globalInfra");
  bodyEl.innerHTML = `
    <div class="info-card">
      <div class="form-label">${esc(t("inspInfra.scale"))}</div>
      <div class="node-pills" style="margin-top:4px">
        <span class="pill">${esc(t("inspInfra.nodesCount", { count: appState.live.connected ? (appState.nodeHub.nodes || []).length : t("common.unknown") }))}</span>
        <span class="pill">${esc(t("inspInfra.agentsCount", { count: appState.live.connected ? (appState.live.workers || []).length : t("common.unknown") }))}</span>
        <span class="pill">${esc(t("inspInfra.externalServersCount", { count: model.externalEnvs.length }))}</span>
      </div>
      <div class="action-row" style="margin-top:10px">
        <button id="btn-ov-pair-worker" class="btn btn-primary btn-xs">${esc(t("build.infraPairBtn"))}</button>
        <button id="btn-ov-add-ssh" class="btn btn-secondary btn-xs">${esc(t("inspInfra.addSshServer"))}</button>
      </div>
    </div>
  `;
  document.getElementById("btn-ov-pair-worker")?.addEventListener("click", () => {
    appState.selection = { type: "infra_host", hostKey: "host:broker-local", nodeId: "" };
    renderCanvas();
    renderInspector();
  });
  document.getElementById("btn-ov-add-ssh")?.addEventListener("click", () => {
    addNewCard("env", { workerNodeId: "", envType: "ssh", placeOnProject: false });
  });
}

function renderInfraHostInspector(titleEl, bodyEl, sel) {
  const model = buildInfraGraphModel();
  const host = model.hosts.find((h) => h.infraId === sel.hostKey);
  if (!host) {
    appState.selection = null;
    renderInspector();
    return;
  }

  if (host.hostKind === "broker") {
    titleEl.textContent = t("inspInfra.brokerTitle");
    const pairRes = appState.nodeHub.pairingResult;
    const defaultUrl = pairRes?.broker_url || appState.live.brokerUrl || window.location.origin;
    bodyEl.innerHTML = `
      <div class="info-card" style="border-left:4px solid var(--project)">
        <div style="display:flex;justify-content:space-between;align-items:center">
          <strong>${esc(t("inspInfra.brokerControlPlane"))}</strong>
          <span class="pill">${esc(appState.live.connected ? t("inspInfra.connected") : t("inspInfra.disconnected"))}</span>
        </div>
        <div class="muted text-xs" style="margin-top:4px">${t("inspInfra.listenMeta", { sub: esc(host.sub), mode: esc(host.networkMode) })}</div>
        <div class="muted text-xs" style="margin-top:2px">${t("inspInfra.routedEnvs", { count: host.routedEnvCount })}</div>
      </div>

      <div class="info-card">
        <div class="form-label">${esc(t("inspInfra.pairSectionTitle"))}</div>
        <div class="form-group" style="margin-top:6px">
          <label class="form-label">${esc(t("inspInfra.pairUrlLabel"))}</label>
          <input id="inf-pair-url" class="input" value="${esc(defaultUrl)}" />
        </div>
        <div class="form-row">
          <div class="form-group">
            <label class="form-label">${esc(t("inspInfra.pairNodeIdLabel"))}</label>
            <input id="inf-pair-nid" class="input" placeholder="${esc(t("inspInfra.pairNodeIdPlaceholder"))}" />
          </div>
          <div class="form-group">
            <label class="form-label">${esc(t("inspInfra.pairModeLabel"))}</label>
            <select id="inf-pair-mode" class="select">
              <option value="local">local</option>
              <option value="lan">lan</option>
              <option value="tailscale">tailscale</option>
              <option value="public_https">public_https</option>
            </select>
          </div>
        </div>
        <div class="action-row">
          <button id="btn-inf-gen-pair" class="btn btn-primary btn-xs">${esc(t("inspInfra.genPairBtn"))}</button>
          <button id="btn-inf-open-nh" class="btn btn-secondary btn-xs">${esc(t("inspInfra.openFullNodeHub"))}</button>
        </div>
        ${
          pairRes
            ? `<div style="margin-top:10px;display:flex;flex-direction:column;gap:6px">
                <div style="text-align:right">${pairingRevealButtonHtml()}</div>
                <div class="nh-cmd-box">
                  <div class="nh-cmd-head"><span>Linux / WSL2 / macOS</span><button class="btn btn-ghost btn-xs" data-inf-copy="bash">${esc(t("inspInfra.copy"))}</button></div>
                  ${pairingCommandHtml(pairRes, "bash")}
                </div>
                <div class="nh-cmd-box">
                  <div class="nh-cmd-head"><span>Windows PowerShell</span><button class="btn btn-ghost btn-xs" data-inf-copy="powershell">${esc(t("inspInfra.copy"))}</button></div>
                  ${pairingCommandHtml(pairRes, "powershell")}
                </div>
              </div>`
            : ""
        }
      </div>

      <div class="action-row">
        <button id="btn-inf-broker-ssh-env" class="btn btn-secondary btn-xs">${esc(t("inspInfra.addBrokerSshEnv"))}</button>
      </div>
    `;
    document.getElementById("btn-inf-gen-pair")?.addEventListener("click", async () => {
      try {
        const res = await apiFetch("/api/live/nodes/pairing-tokens", {
          method: "POST",
          body: JSON.stringify({
            broker_url: document.getElementById("inf-pair-url").value.trim(),
            suggested_node_id: document.getElementById("inf-pair-nid").value.trim() || undefined,
            network_mode: document.getElementById("inf-pair-mode").value,
          }),
        });
        appState.nodeHub.pairingResult = res;
        appState.nodeHub.pairingRevealed = false;
        renderInspector();
        showToast(t("inspInfra.pairGeneratedToast"), "success");
      } catch (err) {
        showToast(t("inspInfra.pairFailedToast", { message: err.message }), "error");
      }
    });
    bodyEl.querySelectorAll("[data-inf-copy]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const cmd = appState.nodeHub.pairingResult?.commands?.[btn.dataset.infCopy];
        if (cmd) copyTextWithToast(cmd, t("nh.copyCmdLabel", { kind: btn.dataset.infCopy }));
      });
    });
    bindPairingReveal(bodyEl, renderInspector);
    document.getElementById("btn-inf-open-nh")?.addEventListener("click", () => openNodeHub("pair"));
    document.getElementById("btn-inf-broker-ssh-env")?.addEventListener("click", () =>
      addNewCard("env", { workerNodeId: "", envType: "ssh", placeOnProject: false })
    );
    return;
  }

  // Worker Host Inspector
  const nid = host.nodeId;
  const nh = host.nhNode;
  const discovered = nh?.discovered_tools || [];
  const activeDiag =
    (appState.nodeHub.selectedNodeId === nid ? appState.nodeHub.activeDiag : null) ||
    (nh?.recent_diagnostics || [])[0] ||
    null;

  titleEl.textContent = t("inspInfra.nodeTitle", { icon: host.osIcon, id: nid });
  bodyEl.innerHTML = `
    <div class="info-card">
      <div style="display:flex;justify-content:space-between;align-items:center">
        <strong>${esc(nid)}</strong>
        <span class="pill tag-status-${esc(NODE_STATUS_META[host.status]?.cls || "UNKNOWN")}" title="${esc(host.status)}">${esc(nodeStatusText(host.status))}</span>
      </div>
      <div class="muted text-xs" style="margin-top:4px">${esc(host.sub)}</div>
      <div class="muted text-xs" style="margin-top:2px">
        ${t("inspInfra.nodeCounts", { agents: host.agents.length, envs: host.routedEnvCount })}
        ${host.routedEnvCount > 0 ? `<span style="color:var(--ok-ink)">${esc(t("inspInfra.autoEnvMcp"))}</span>` : ""}
      </div>
    </div>

    <div class="info-card">
      <div class="form-label">${esc(t("inspInfra.diagSectionTitle"))}</div>
      <div class="action-row" style="margin-top:6px">
        <button id="btn-inf-w-ping" class="btn btn-secondary btn-xs">📡 Ping</button>
        <button id="btn-inf-w-probe" class="btn btn-secondary btn-xs">🔍 Probe</button>
        <button id="btn-inf-w-smoke" class="btn btn-primary btn-xs">${esc(t("inspInfra.smokeBtn"))}</button>
        <button id="btn-inf-w-envmcp" class="btn btn-secondary btn-xs">${esc(t("inspInfra.syncEnvMcpBtn"))}</button>
      </div>
      ${activeDiag ? `<div style="margin-top:8px">${renderDiagnosticResultCard(activeDiag)}</div>` : ""}
    </div>

    <div class="info-card">
      <div class="form-label">${esc(t("inspInfra.discoveredCliTitle"))}</div>
      ${
        discovered.length === 0
          ? `<div class="muted text-xs" style="margin-top:4px">${esc(t("inspInfra.noScanRecord", { id: nid }))}</div>`
          : `<div style="display:flex;flex-direction:column;gap:6px;margin-top:6px">
              ${discovered
                .map(
                  (tool, idx) => `
                <div class="nh-tool-card ${tool.available ? "avail" : ""}" style="padding:7px 9px">
                  <div style="display:flex;justify-content:space-between;align-items:center">
                    <strong class="text-xs">${tool.available ? "🟢" : "⚪"} ${esc(tool.name)}</strong>
                    <span class="pill">${esc(tool.executor_type)}</span>
                  </div>
                  <div style="display:flex;gap:6px;margin-top:4px">
                    <input class="input nh-tool-id-input" data-inf-twid="${idx}" value="${esc(tool.recommended_agent_id || "")}" />
                    <button class="btn btn-secondary btn-xs" data-inf-enable-tool="${idx}">${esc(t("inspInfra.enableAsAgent"))}</button>
                  </div>
                </div>
              `
                )
                .join("")}
            </div>`
      }
      <div class="action-row" style="margin-top:8px">
        <button id="btn-inf-manage-ex" class="btn btn-secondary btn-xs">${esc(t("inspInfra.openAdvancedAgentCfg"))}</button>
      </div>
    </div>

    <div class="action-row">
      <button id="btn-inf-w-local-env" class="btn btn-secondary btn-xs">${esc(t("inspInfra.addLocalEnv"))}</button>
      <button id="btn-inf-w-ssh-env" class="btn btn-secondary btn-xs">${esc(t("inspInfra.addDialerServer"))}</button>
    </div>
  `;

  const runDiagAndRefresh = async (kind) => {
    appState.nodeHub.selectedNodeId = nid;
    await triggerNodeDiagnostic(nid, kind, "");
    renderInspector();
  };
  document.getElementById("btn-inf-w-ping")?.addEventListener("click", () => runDiagAndRefresh("ping"));
  document.getElementById("btn-inf-w-probe")?.addEventListener("click", () => runDiagAndRefresh("probe"));
  document.getElementById("btn-inf-w-smoke")?.addEventListener("click", () => runDiagAndRefresh("smoke_test"));
  document.getElementById("btn-inf-w-envmcp")?.addEventListener("click", async () => {
    try {
      await saveNow();
      await apiFetch("/api/policy/publish", {
        method: "POST",
        body: JSON.stringify({ canvas_id: getActiveCanvas().id }),
      });
      await runDiagAndRefresh("provision_env_mcp");
      showToast(t("inspInfra.syncedEnvMcpToast", { id: nid }), "success");
    } catch (err) {
      showToast(t("inspInfra.syncFailedToast", { message: err.message }), "error");
    }
  });
  bodyEl.querySelectorAll("[data-inf-enable-tool]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const idx = Number(btn.dataset.infEnableTool);
      const tool = discovered[idx];
      if (!tool) return;
      const customWid = (bodyEl.querySelector(`[data-inf-twid="${idx}"]`)?.value || tool.recommended_agent_id || "")
        .trim()
        .toLowerCase();
      if (!/^[a-z0-9][a-z0-9_-]{1,31}$/.test(customWid)) {
        showToast(t("inspInfra.invalidAgentIdToast"), "warn");
        return;
      }
      const heldType = agentIdTypeConflict(customWid, tool.executor_type, nh?.configured_executors || [], nh?.executors || []);
      if (heldType) {
        showToast(t("nh.agentIdTakenOtherType", { id: customWid, type: heldType }), "warn");
        return;
      }
      const exPayload = {
        agent_id: customWid,
        name: tool.name,
        executor_type: tool.executor_type,
        adapter_mode: tool.adapter_mode || "cli_exec",
        binary: tool.binary || tool.executor_type,
        command_template: tool.command_template || undefined,
        command: tool.command || undefined,
        max_concurrency: 1,
        enabled: true,
      };
      try {
        await apiFetch(`/api/live/nodes/${encodeURIComponent(nid)}/executors`, {
          method: "POST",
          body: JSON.stringify(exPayload),
        });
        await addLiveExecutorToCanvas(exPayload, nh || { node_id: nid }, { closeModal: false });
        await refreshNodeHubData({ silent: true });
        await refreshLiveSnapshot({ silent: true });
        renderAll({ forceInspector: true });
      } catch (err) {
        showToast(t("inspInfra.enableAgentFailedToast", { message: err.message }), "error");
      }
    });
  });
  document.getElementById("btn-inf-manage-ex")?.addEventListener("click", () => {
    appState.nodeHub.selectedNodeId = nid;
    openNodeHub("executors");
  });
  document.getElementById("btn-inf-w-local-env")?.addEventListener("click", () =>
    addNewCard("env", { workerNodeId: nid, envType: "local", placeOnProject: false })
  );
  document.getElementById("btn-inf-w-ssh-env")?.addEventListener("click", () =>
    addNewCard("env", { workerNodeId: nid, envType: "ssh", placeOnProject: false })
  );
}

function renderInfraEdgeInspector(titleEl, bodyEl, sel) {
  const env = (appState.data?.inventory?.envs || []).find((e) => e.id === sel.envId);
  if (!env) {
    appState.selection = null;
    renderInspector();
    return;
  }
  const workerIds = collectInfraHostIds();
  const curWid = String(env.worker_node_id || "").trim();
  const viaLabel = curWid && curWid !== "broker-local" ? t("inspInfra.viaNode", { id: curWid }) : "Broker";
  titleEl.textContent = t("inspInfra.edgeTitle");
  bodyEl.innerHTML = `
    <div class="info-card" style="border-left:4px solid var(--ok)">
      <div style="font-weight:700;font-size:13px;margin-bottom:4px">${esc(viaLabel)} ──▶ 🖧 ${esc(env.name)}</div>
      <div class="muted text-xs" style="line-height:1.55">
        ${esc(t("inspInfra.targetAddr"))}<code>${esc(env.host || "-")}${env.port ? ":" + env.port : ""}</code> (${esc(env.env_type)})<br/>
        ${esc(t("inspInfra.recentProbe"))}${esc(env.status?.detail || t("inspInfra.notProbedYet"))}
      </div>
    </div>
    <div class="form-group">
      <label class="form-label">${esc(t("inspInfra.switchDialerLabel"))}</label>
      <select id="inf-edge-host-sel" class="select">
        <option value="" ${!curWid || curWid === "broker-local" ? "selected" : ""}>${esc(t("inspInfra.brokerDirectOption"))}</option>
        ${workerIds
          .map((nid) => `<option value="${esc(nid)}" ${curWid === nid ? "selected" : ""}>${esc(t("inspInfra.nodeOption", { id: nid }))}</option>`)
          .join("")}
      </select>
    </div>
    <div class="action-row">
      <button id="btn-inf-edge-probe" class="btn btn-primary btn-xs">${esc(t("inspInfra.probeFromBtn", { via: viaLabel }))}</button>
      <button id="btn-inf-edge-edit-env" class="btn btn-secondary btn-xs">${esc(t("inspInfra.editServerParams"))}</button>
    </div>
  `;
  document.getElementById("inf-edge-host-sel")?.addEventListener("change", (e) => {
    rewireInfraEnvHost(env.id, e.target.value);
  });
  document.getElementById("btn-inf-edge-probe")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-inf-edge-probe");
    if (btn) {
      btn.disabled = true;
      btn.textContent = t("inspInfra.probingTcpSsh");
    }
    try {
      await saveNow();
      const res = await apiFetch(`/api/envs/${encodeURIComponent(env.id)}/probe`, {
        method: "POST",
        body: JSON.stringify({ worker_node_id: env.worker_node_id || "" }),
      });
      env.status = {
        state: res.probe.state,
        detail: res.probe.detail,
        latency_ms: res.probe.latency_ms,
        ssh_auth_ok: res.probe.ssh_auth_ok,
        via_worker: res.via_worker,
        last_probed_at: res.probe.last_probed_at,
      };
      renderCanvas();
      renderInspector();
      showToast(
        t("inspInfra.probeResultToast", {
          status: res.probe.ok ? t("inspInfra.probeOk") : t("inspInfra.probeFail"),
          ms: res.probe.latency_ms,
          detail: res.probe.detail,
        }),
        res.probe.ok && res.probe.ssh_auth_ok !== false ? "success" : "warn"
      );
    } catch (err) {
      showToast(t("inspInfra.probeFailedToast", { message: err.message }), "error");
      renderInspector();
    }
  });
  document.getElementById("btn-inf-edge-edit-env")?.addEventListener("click", () => {
    appState.selection = { type: "card", id: env.id };
    renderCanvas();
    renderInspector();
  });
}
