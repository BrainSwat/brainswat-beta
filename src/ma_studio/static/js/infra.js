/* Topology Studio · 全局设施 view. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- L0 Global Infrastructure Topology Helpers & Renderer ---------------- */

function resolveAgentWorkerNodeId(agent) {
  if (!agent) return "";
  const liveW = (appState.live.workers || []).find((w) => w.agent_id === agent.id);
  if (liveW?.node_id) return liveW.node_id;
  for (const n of appState.nodeHub.nodes || []) {
    if ((n.executors || []).some((e) => e.agent_id === agent.id)) return n.node_id;
    if ((n.configured_executors || []).some((e) => e.agent_id === agent.id)) return n.node_id;
  }
  const ep = String(agent.connector?.endpoint || "").trim();
  const m = ep.match(/^([a-zA-Z0-9][a-zA-Z0-9_-]{1,31}):\/\//);
  if (m) {
    const scheme = m[1].toLowerCase();
    if (!["local", "http", "https", "ssh", "ws", "wss", "broker", "tcp"].includes(scheme)) {
      return m[1];
    }
  }
  return "";
}

function isHostLocalEnv(env) {
  if (!env) return false;
  const t = String(env.env_type || "local").trim().toLowerCase();
  if (t === "local" || t === "wsl") return true;
  if (t === "docker") {
    const h = String(env.host || "").trim().toLowerCase();
    return !h || ["localhost", "127.0.0.1", "local", "docker"].includes(h) || (!h.includes(".") && !h.includes(":"));
  }
  return false;
}

function collectInfraHostIds() {
  const ids = new Set();
  for (const n of appState.nodeHub.nodes || []) {
    if (n.node_id) ids.add(n.node_id);
  }
  for (const w of appState.live.workers || []) {
    if (w.node_id) ids.add(w.node_id);
  }
  for (const ag of appState.data?.inventory?.agents || []) {
    const nid = resolveAgentWorkerNodeId(ag);
    if (nid) ids.add(nid);
  }
  for (const ev of appState.data?.inventory?.envs || []) {
    const wn = String(ev.worker_node_id || "").trim();
    if (wn && wn !== "broker-local") ids.add(wn);
  }
  return Array.from(ids);
}

function getInfraNodePos(infraId, defX, defY) {
  if (!appState.data.infra_layout || typeof appState.data.infra_layout !== "object") {
    appState.data.infra_layout = { nodes: {} };
  }
  if (!appState.data.infra_layout.nodes) {
    appState.data.infra_layout.nodes = {};
  }
  const map = appState.data.infra_layout.nodes;
  if (!map[infraId] || typeof map[infraId].x !== "number" || typeof map[infraId].y !== "number") {
    map[infraId] = { x: defX, y: defY };
  }
  return map[infraId];
}

function resolveEmbeddedWorkerNodeId(workerIds, nhMap) {
  for (const nid of workerIds) {
    const nh = nhMap.get(nid);
    if (nh?.is_embedded === true || nid === "local-worker") return nid;
  }
  for (const nid of workerIds) {
    const nh = nhMap.get(nid);
    const isOnline = nh?.node_status === "ONLINE";
    const isSameHost =
      nh?.network_mode === "local" ||
      !nh?.tailscale_ip ||
      nh?.tailscale_ip === "127.0.0.1" ||
      nh?.tailscale_ip === "localhost";
    if (isOnline && isSameHost) return nid;
  }
  return null;
}

function buildInfraGraphModel() {
  const invAgents = appState.data?.inventory?.agents || [];
  const invEnvs = appState.data?.inventory?.envs || [];
  const workerIds = collectInfraHostIds();
  const nhMap = new Map((appState.nodeHub.nodes || []).map((n) => [n.node_id, n]));
  const embeddedWorkerId = resolveEmbeddedWorkerNodeId(workerIds, nhMap);

  const brokerAgents = invAgents.filter((a) => !resolveAgentWorkerNodeId(a));
  const legacyBrokerLocalEnvs = invEnvs.filter(
    (e) => isHostLocalEnv(e) && (!e.worker_node_id || e.worker_node_id === "broker-local")
  );
  const unassignedLocalEnvs = embeddedWorkerId ? [] : legacyBrokerLocalEnvs;
  const brokerPos = getInfraNodePos("host:broker-local", 52, 90);
  const brokerState = appState.live.connected ? "ONLINE" : "OFFLINE";

  const hosts = [
    {
      infraId: "host:broker-local",
      hostKind: "broker",
      nodeId: "",
      title: "Broker",
      sub: appState.live.brokerUrl || "http://127.0.0.1:8443",
      osIcon: "🖥️",
      status: brokerState,
      networkMode: appState.nodeHub.networkMode || "local",
      pos: brokerPos,
      agents: brokerAgents,
      unmanagedExecutors: [],
      localEnvs: unassignedLocalEnvs,
      routedEnvCount: invEnvs.filter(
        (e) =>
          (!e.worker_node_id || e.worker_node_id === "broker-local") &&
          (!isHostLocalEnv(e) || !embeddedWorkerId)
      ).length,
      nhNode: null,
    },
  ];

  workerIds.forEach((nid, idx) => {
    const nh = nhMap.get(nid) || null;
    const hostOs = String(nh?.host_os || "").toLowerCase();
    const osIcon = hostOs.includes("win") ? "🪟" : hostOs.includes("darwin") || hostOs.includes("mac") ? "🍎" : "🐧";
    const status = nh?.node_status || "UNKNOWN";
    const hostedAgents = invAgents.filter((a) => resolveAgentWorkerNodeId(a) === nid);
    const managedIds = new Set(hostedAgents.map((a) => a.id));
    const rawEx = [...(nh?.configured_executors || []), ...(nh?.executors || [])];
    const unmanaged = [];
    const seenUn = new Set();
    for (const ex of rawEx) {
      if (ex.agent_id && !managedIds.has(ex.agent_id) && !seenUn.has(ex.agent_id)) {
        seenUn.add(ex.agent_id);
        unmanaged.push(ex);
      }
    }
    const inheritedLocalEnvs = nid === embeddedWorkerId ? legacyBrokerLocalEnvs : [];
    const localEnvs = [
      ...invEnvs.filter((e) => isHostLocalEnv(e) && e.worker_node_id === nid),
      ...inheritedLocalEnvs,
    ];
    const routedEnvCount = invEnvs.filter((e) => e.worker_node_id === nid).length + inheritedLocalEnvs.length;
    const pos = getInfraNodePos(`host:worker:${nid}`, 455, 76 + idx * 290);
    hosts.push({
      infraId: `host:worker:${nid}`,
      hostKind: "worker",
      nodeId: nid,
      title: t("inspInfra.viaNode", { id: nid }),
      sub: `${nh?.host_os || t("infra.nodeFallback")} · ${nh?.network_mode || "local"}${nh?.tailscale_ip && nh.tailscale_ip !== "127.0.0.1" ? ` · ${nh.tailscale_ip}` : ""}`,
      osIcon,
      status,
      networkMode: nh?.network_mode || "local",
      pos,
      agents: hostedAgents,
      unmanagedExecutors: unmanaged,
      localEnvs,
      routedEnvCount,
      nhNode: nh,
    });
  });

  const externalEnvs = invEnvs
    .filter((e) => !isHostLocalEnv(e))
    .map((e, idx) => {
      const defaultX = workerIds.length > 0 ? 895 : 500;
      const pos = getInfraNodePos(e.id, defaultX, 76 + idx * 175);
      return { env: e, infraId: e.id, pos };
    });

  const edges = [];
  for (const h of hosts) {
    if (h.hostKind === "worker") {
      edges.push({
        id: `pair:${h.nodeId}`,
        edgeKind: "pair",
        source: "host:broker-local",
        target: h.infraId,
        nodeId: h.nodeId,
        ok: h.status === "ONLINE" || h.status === "IDLE",
        label: h.status === "ONLINE" ? t("infra.pairedWith", { detail: h.networkMode }) : t("infra.pairedWith", { detail: nodeStatusText(h.status) }),
      });
    }
  }
  for (const ext of externalEnvs) {
    const wn = String(ext.env.worker_node_id || "").trim();
    const srcHostId = wn && wn !== "broker-local" ? `host:worker:${wn}` : "host:broker-local";
    const st = ext.env.status?.state || "";
    const sshOk = ext.env.status?.ssh_auth_ok;
    const proto = String(ext.env.env_type || "ssh").toUpperCase();
    const portTag = ext.env.port ? `:${ext.env.port}` : "";
    let statusTag = "";
    if (st === "IDLE" && sshOk === true) statusTag = t("infra.sshKeyOk");
    else if (st === "IDLE" && sshOk === false) statusTag = t("infra.sshKeyFail");
    else if (st === "IDLE") statusTag = t("infra.tcpReachable");
    else if (st === "FAULT") statusTag = t("infra.unreachableTag");
    edges.push({
      id: `dial:${ext.env.id}`,
      edgeKind: "dial",
      envId: ext.env.id,
      workerNodeId: wn === "broker-local" ? "" : wn,
      source: srcHostId,
      target: ext.infraId,
      ok: st === "IDLE" && sshOk !== false,
      warn: st === "FAULT" || sshOk === false,
      label: `→ ${proto}${portTag}${statusTag}`,
    });
  }

  return { hosts, externalEnvs, edges };
}

function getInfraGeometryMap(model = null) {
  const m = model || buildInfraGraphModel();
  const geom = new Map();
  for (const h of m.hosts) {
    const el = document.querySelector(`.graph-node[data-infra-id="${CSS.escape(h.infraId)}"]`);
    geom.set(h.infraId, { x: h.pos.x, y: h.pos.y, w: el ? el.offsetWidth : 344, h: el ? el.offsetHeight : 210 });
  }
  for (const ext of m.externalEnvs) {
    const el = document.querySelector(`.graph-node[data-infra-id="${CSS.escape(ext.infraId)}"]`);
    geom.set(ext.infraId, { x: ext.pos.x, y: ext.pos.y, w: el ? el.offsetWidth : 268, h: el ? el.offsetHeight : 124 });
  }
  return geom;
}

function renderInfraEdges(model = null) {
  const m = model || buildInfraGraphModel();
  const geom = getInfraGeometryMap(m);
  const edgeLayer = document.getElementById("edge-layer");
  edgeLayer.innerHTML = m.edges
    .map((edge) => {
      const srcG = geom.get(edge.source);
      const dstG = geom.get(edge.target);
      if (!srcG || !dstG) return "";
      const { path, midX, midY } = computeBezier(srcG, dstG);
      const isSelected =
        appState.selection?.type === "infra_edge" && appState.selection.envId === edge.envId && edge.edgeKind === "dial";
      const classes = ["edge-path"];
      let marker = 'marker-end="url(#arrow-default)"';
      if (isSelected) {
        classes.push("edge-selected");
        marker = 'marker-end="url(#arrow-selected)"';
      } else if (edge.edgeKind === "pair") {
        classes.push(edge.ok ? "edge-infra-pair" : "edge-infra-warn");
        marker = edge.ok ? 'marker-end="url(#arrow-default)"' : 'marker-end="url(#arrow-infra-warn)"';
      } else if (edge.ok) {
        classes.push("edge-infra-ok");
        marker = 'marker-end="url(#arrow-infra-ok)"';
      } else if (edge.warn) {
        classes.push("edge-infra-warn");
        marker = 'marker-end="url(#arrow-infra-warn)"';
      }
      const labelWidth = Math.max(82, edge.label.length * 7.2 + 18);
      return `
        <g data-infra-edge="${esc(edge.id)}">
          <path class="edge-path-hit" data-infra-edge-hit="${esc(edge.id)}" d="${path}" />
          <path class="${classes.join(" ")}" d="${path}" ${marker} />
          <g class="edge-label-group ${isSelected ? "selected" : ""}" data-infra-edge-hit="${esc(edge.id)}" transform="translate(${midX}, ${midY})">
            <rect class="edge-label-bg" x="${-labelWidth / 2}" y="-10" width="${labelWidth}" height="20" />
            <text class="edge-label-text" x="0" y="0">${esc(edge.label)}</text>
          </g>
        </g>
      `;
    })
    .join("");

  edgeLayer.querySelectorAll("[data-infra-edge-hit]").forEach((el) => {
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      const eid = el.dataset.infraEdgeHit;
      const found = m.edges.find((x) => x.id === eid);
      if (!found) return;
      if (found.edgeKind === "pair") {
        appState.selection = { type: "infra_host", hostKey: found.target, nodeId: found.nodeId };
      } else {
        appState.selection = { type: "infra_edge", envId: found.envId, workerNodeId: found.workerNodeId };
      }
      renderCanvas();
      renderInspector();
    });
  });
}

async function rewireInfraEnvHost(envId, newWorkerNodeId) {
  const env = (appState.data?.inventory?.envs || []).find((e) => e.id === envId);
  if (!env) return;
  const cleanWid = newWorkerNodeId === "broker-local" ? "" : String(newWorkerNodeId || "").trim();
  env.worker_node_id = cleanWid;
  appState.selection = { type: "infra_edge", envId: env.id, workerNodeId: cleanWid };
  renderCanvas();
  renderInspector();
  await saveNow();
  try {
    await apiFetch("/api/policy/publish", {
      method: "POST",
      body: JSON.stringify({ canvas_id: getActiveCanvas().id }),
    });
    if (cleanWid) {
      await apiFetch(`/api/live/nodes/${encodeURIComponent(cleanWid)}/diagnostics`, {
        method: "POST",
        body: JSON.stringify({ kind: "provision_env_mcp" }),
      });
    }
  } catch (err) {
    showToast(t("infra.rewirePolicyFailedToast", { message: err.message }), "error");
    return;
  }
  showToast(
    cleanWid
      ? t("infra.rewireToNodeToast", { name: env.name, node: cleanWid })
      : t("infra.rewireToBrokerToast", { name: env.name }),
    "success"
  );
}

function finishInfraConnection(targetInfraId) {
  const conn = appState.connecting;
  appState.connecting = null;
  document.getElementById("temp-edge").classList.add("hidden");
  if (!conn || !conn.isInfra || conn.sourceId === targetInfraId) return;

  const src = conn.sourceId;
  const dst = targetInfraId;
  const isHost = (id) => id === "host:broker-local" || id.startsWith("host:worker:");
  const hostToWid = (id) => (id.startsWith("host:worker:") ? id.slice("host:worker:".length) : "");

  if (isHost(src) && !isHost(dst)) {
    rewireInfraEnvHost(dst, hostToWid(src));
  } else if (!isHost(src) && isHost(dst)) {
    rewireInfraEnvHost(src, hostToWid(dst));
  } else {
    showToast(t("infra.connectHintToast"), "info");
  }
}

function renderInfraCanvas() {
  applyStageTransform();
  document.getElementById("focus-banner")?.classList.add("hidden");
  const model = buildInfraGraphModel();
  const nodeLayer = document.getElementById("node-layer");

  const hostsHtml = model.hosts
    .map((h) => {
      const isSelected = appState.selection?.type === "infra_host" && appState.selection.hostKey === h.infraId;
      const dotClass =
        h.status === "ONLINE" || h.status === "IDLE"
          ? "status-IDLE"
          : h.status === "FAULT"
          ? "status-FAULT"
          : "status-OFFLINE";
      const envMcpBadge =
        h.hostKind === "worker" && h.routedEnvCount > 0
          ? `<span class="pill" style="color:var(--ok-ink);border-color:var(--ok-line);background:var(--ok-bg)" title="${esc(t("infra.envMcpBadgeTitle", { count: h.routedEnvCount }))}">🔌 ma-env (${h.routedEnvCount})</span>`
          : h.hostKind === "broker" && h.routedEnvCount > 0
          ? `<span class="pill" style="color:var(--project-ink);border-color:var(--project-line);background:var(--project-bg)">${esc(t("infra.envGatewayBadge", { count: h.routedEnvCount }))}</span>`
          : "";

      const agentSlotsHtml =
        h.agents.length === 0 && h.unmanagedExecutors.length === 0
          ? `<div class="infra-slot-empty">${esc(h.hostKind === "broker" ? t("infra.brokerNoAgents") : t("infra.nodeNoAgents"))}</div>`
          : [
              ...h.agents.map((ag) => {
                const eff = getEffectiveAgentStatus(ag);
                const effSt = eff.state || "IDLE";
                const roleInfo = getCanvasAgentRoleInfo(ag);
                const slotSel = appState.selection?.type === "card" && appState.selection.id === ag.id;
                const liveW = (appState.live.workers || []).find((w) => w.agent_id === ag.id);
                const providerType = resolveAgentProviderType(ag, liveW);
                const modelTag = (ag.provider?.model_hint || liveW?.model_hint || providerType || "").trim();
                const effTag = effectiveEffort(providerType, ag.provider?.reasoning_effort ?? liveW?.reasoning_effort, acpEffortLevels(liveW));
                const agIcon = typeof agentIconForAgent === "function" ? agentIconForAgent(ag, liveW) : "";
                return `
                  <div class="infra-slot-item ${slotSel ? "slot-selected" : ""}" data-infra-slot-agent="${esc(ag.id)}" title="${esc(t("infra.agentSlotTitle"))}">
                    <div class="infra-slot-left">
                      <span class="status-dot status-${esc(effSt)}" title="${esc(getAgentStatusDotTitle(ag, eff))}"></span>
                      ${agIcon || `<span>${roleInfo.isBrain ? "🧠" : "⚙️"}</span>`}
                      <span class="infra-slot-name">${esc(ag.name)}</span>
                    </div>
                    <span class="infra-slot-meta">${esc(modelTag || "cli")}${effTag ? ` · ${esc(effTag)}` : ""}</span>
                  </div>
                `;
              }),
              ...h.unmanagedExecutors.map(
                (ex) => `
                  <div class="infra-slot-item" data-infra-adopt-ex="${esc(ex.agent_id)}" data-infra-adopt-node="${esc(h.nodeId)}" title="${esc(t("infra.adoptExTitle"))}">
                    <div class="infra-slot-left">
                      <span class="status-dot status-IDLE"></span>
                      ${typeof agentIconForAgent === "function" ? agentIconForAgent(null, ex) : ""}<span class="infra-slot-name">${esc(ex.agent_id)}</span>
                    </div>
                    <span class="infra-slot-meta" style="color:var(--project-ink)">${esc(t("infra.adoptExMeta", { type: ex.executor_type }))}</span>
                  </div>
                `
              ),
            ].join("");

      const localEnvSlotsHtml =
        h.localEnvs.length === 0
          ? `<div class="infra-slot-empty">${esc(t("infra.noLocalEnvs"))}</div>`
          : h.localEnvs
              .map((ev) => {
                const slotSel = appState.selection?.type === "card" && appState.selection.id === ev.id;
                const st = ev.status?.state || "IDLE";
                return `
                  <div class="infra-slot-item ${slotSel ? "slot-selected" : ""}" data-infra-slot-env="${esc(ev.id)}" title="${esc(t("infra.localEnvSlotTitle"))}">
                    <div class="infra-slot-left">
                      <span class="status-dot status-${esc(st)}"></span>
                      <span>📦</span>
                      <span class="infra-slot-name">${esc(ev.name)}</span>
                    </div>
                    <span class="infra-slot-meta">${esc(ev.env_type)}${ev.host && ev.host !== "localhost" ? ` · ${esc(ev.host)}` : ""}</span>
                  </div>
                `;
              })
              .join("");

      const brainStatus = appState.live.brainStatus;
      let brainPillHtml = "";
      if (h.hostKind === "broker") {
        const activeBrains = (appState.live.brains || []).filter((b) => !b.revoked_at);
        const primaryBrain =
          activeBrains.find((b) =>
            ["FAILED", "NEEDS_TRUST", "INTERACTIVE_CONFLICT", "CIRCUIT_OPEN"].includes(b.driver_state || "")
          ) ||
          activeBrains.find((b) => ["RUNNING", "TURN_RUNNING", "IDLE"].includes(b.driver_state || "")) ||
          activeBrains.find((b) => b.online) ||
          activeBrains[0] ||
          null;
        if (primaryBrain && appState.live.connected) {
          const driver = getBrainDriverInfo(primaryBrain);
          brainPillHtml = `<span class="pill ${esc(driver.pillClass)}" title="${esc(driver.title)}">🧠 ${esc(driver.label)}</span>`;
        } else if (!brainStatus || brainStatus.known === false) {
          brainPillHtml = `<span class="pill pill-brain-disconnected" title="${esc(t("infra.brainUnknownTitle"))}">${esc(t("infra.brainUnknownPill"))}</span>`;
        } else if (brainStatus.waiting > 0 || brainStatus.connected) {
          const brainTitle = brainStatus.last_seen_at
            ? t("infra.brainAttachedSeen", { time: brainStatus.last_seen_at })
            : t("live.brainInteractive");
          brainPillHtml = `<span class="pill pill-brain" title="${esc(brainTitle)}">${esc(t("live.pillAttachedLabel"))}</span>`;
        } else {
          brainPillHtml = `<span class="pill pill-brain-disconnected" title="${esc(t("live.brainUnmanagedTitle"))}">${esc(t("live.pillUnmanagedLabel"))}</span>`;
        }
      }

      const brokerBodyHtml = `
            ${
              h.agents.length > 0
                ? `<div class="infra-slot-group">
                    <div class="infra-slot-head" title="${esc(t("infra.unboundAgentsTitle"))}">
                      <span>${esc(t("infra.unboundAgentsHead", { count: h.agents.length }))}</span>
                    </div>
                    ${agentSlotsHtml}
                  </div>`
                : ""
            }
            ${
              h.localEnvs.length > 0
                ? `<div class="infra-slot-group">
                    <div class="infra-slot-head">
                      <span>${esc(t("infra.unassignedLocalEnvsHead", { count: h.localEnvs.length }))}</span>
                    </div>
                    ${localEnvSlotsHtml}
                  </div>`
                : ""
            }
      `;

      const workerBodyHtml = `
            <div class="infra-slot-group">
              <div class="infra-slot-head">
                <span>${esc(t("infra.agentsGroupHead", { count: h.agents.length }))}</span>
                <button class="infra-slot-add-btn" data-infra-add-agent="${esc(h.nodeId)}" title="${esc(t("infra.addAgentBtnTitle"))}">${esc(t("infra.addBtn"))}</button>
              </div>
              ${agentSlotsHtml}
            </div>
            <div class="infra-slot-group">
              <div class="infra-slot-head">
                <span>${esc(t("infra.localEnvsGroupHead", { count: h.localEnvs.length }))}</span>
                <button class="infra-slot-add-btn" data-infra-add-local-env="${esc(h.nodeId)}" title="${esc(t("infra.addLocalEnvBtnTitle"))}">${esc(t("infra.addBtn"))}</button>
              </div>
              ${localEnvSlotsHtml}
            </div>
      `;

      return `
        <div class="graph-node kind-infra-host host-${esc(h.hostKind)} state-${esc(h.status)} ${isSelected ? "selected" : ""}"
             data-infra-id="${esc(h.infraId)}"
             data-infra-host="${esc(h.infraId)}"
             data-infra-node-id="${esc(h.nodeId)}"
             style="left:${h.pos.x}px; top:${h.pos.y}px">
          ${h.hostKind === "worker" ? `<div class="port port-left" data-infra-port="${esc(h.infraId)}" data-port-side="left" title="${esc(t("infra.portPairTitle"))}"></div>` : ""}
          <div class="port port-right" data-infra-port="${esc(h.infraId)}" data-port-side="right" title="${esc(t("infra.portDialTitle"))}"></div>
          <div class="infra-host-head">
            <div class="infra-host-title-wrap">
              <span class="status-dot ${dotClass}"></span>
              <span class="infra-host-icon">${h.osIcon}</span>
              <div style="min-width:0">
                <div class="infra-host-title">${esc(h.title)}</div>
                <div class="infra-host-sub">${esc(h.sub)}</div>
              </div>
            </div>
            ${h.hostKind === "broker" ? `<span class="node-kind-tag tag-broker">Broker</span>` : `<span class="node-kind-tag tag-status-${esc(NODE_STATUS_META[h.status]?.cls || "UNKNOWN")}" title="${esc(h.status)}">${esc(nodeStatusText(h.status))}</span>`}
          </div>
          <div class="infra-host-body">
            <div class="node-pills">
              ${brainPillHtml}
              ${envMcpBadge}
              ${h.hostKind === "broker" ? `<span class="pill">${esc(t("infra.modePill", { mode: h.networkMode }))}</span>` : nodeVersionPillHtml(h.nhNode)}
            </div>
            ${h.nhNode ? renderNodeUpgradeCard(h.nhNode) : ""}
            ${h.nhNode ? renderNodeEnvProbeCard(h.nhNode) : ""}
            ${h.hostKind === "broker" ? brokerBodyHtml : workerBodyHtml}
            <div style="display:flex;justify-content:space-between;gap:6px">
              ${
                h.hostKind === "broker"
                  ? `<button class="btn btn-secondary btn-xs" style="flex:1" data-infra-pair-btn="1">${esc(t("build.infraPairBtn"))}</button>`
                  : `<button class="btn btn-secondary btn-xs" style="flex:1" data-infra-diag-btn="${esc(h.nodeId)}">${esc(t("infra.diagBtn"))}</button>`
              }
              <button class="btn btn-ghost btn-xs" data-infra-add-remote-env="${esc(h.nodeId)}" title="${esc(t("infra.addRemoteEnvTitle"))}">${esc(t("infra.addRemoteEnvBtn"))}</button>
            </div>
          </div>
        </div>
      `;
    })
    .join("");

  const extEnvsHtml = model.externalEnvs
    .map(({ env, infraId, pos }) => {
      const isSelected = appState.selection?.type === "card" && appState.selection.id === env.id;
      const envSt = env.status?.state || "";
      const dotHtml = envSt
        ? `<span class="status-dot status-${esc(envSt)}" title="${esc(env.status?.detail || envSt)}"></span>`
        : `<span class="dot dot-env"></span>`;
      const sshBadge =
        env.status?.ssh_auth_ok === true
          ? `<span class="pill" style="color:var(--ok-ink);border-color:var(--ok-line);background:var(--ok-bg)">${esc(t("infra.sshKeyOkBadge"))}</span>`
          : env.status?.ssh_auth_ok === false
          ? `<span class="pill" style="color:var(--warn-ink);border-color:var(--warn-line);background:var(--warn-bg)">${esc(t("infra.sshKeyFailBadge"))}</span>`
          : "";
      const rttBadge =
        envSt === "IDLE" && env.status?.latency_ms !== undefined
          ? `<span class="pill" style="color:var(--ok-ink)">${env.status.latency_ms}ms</span>`
          : envSt === "FAULT"
          ? `<span class="pill" style="color:var(--danger-ink)">${esc(t("cards.envUnreachable"))}</span>`
          : "";

      return `
        <div class="graph-node kind-env ${isSelected ? "selected" : ""}"
             data-infra-id="${esc(infraId)}"
             style="left:${pos.x}px; top:${pos.y}px">
          <div class="port port-left" data-infra-port="${esc(infraId)}" data-port-side="left" title="${esc(t("infra.extPortTitle"))}"></div>
          <div class="node-head">
            <div class="node-head-left">
              ${dotHtml}
              <span class="node-title" title="${esc(env.name)}">🖧 ${esc(env.name)}</span>
            </div>
            <span class="node-kind-tag tag-env">${esc(String(env.env_type || "ssh").toUpperCase())}</span>
          </div>
          <div class="node-body">
            <div class="node-pills">
              <span class="pill">${esc(env.host || "-")}${env.port ? ":" + env.port : ""}</span>
              <span class="pill">${esc(env.os || "linux")}</span>
              ${sshBadge}
              ${rttBadge}
            </div>
            <div class="node-desc">${esc(env.summary_hint || env.base_prompt || t("infra.extDefaultDesc"))}</div>
          </div>
        </div>
      `;
    })
    .join("");

  nodeLayer.innerHTML = hostsHtml + extEnvsHtml;

  // Bind slot & button clicks before card drag
  bindNodeEnvProbeButtons(nodeLayer);
  bindNodeUpgradeButtons(nodeLayer);
  nodeLayer.querySelectorAll("[data-infra-slot-agent]").forEach((el) => {
    el.addEventListener("mousedown", (e) => e.stopPropagation());
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      appState.selection = { type: "card", id: el.dataset.infraSlotAgent };
      renderCanvas();
      renderInspector();
    });
  });

  nodeLayer.querySelectorAll("[data-infra-adopt-ex]").forEach((el) => {
    el.addEventListener("mousedown", (e) => e.stopPropagation());
    el.addEventListener("click", async (e) => {
      e.stopPropagation();
      const wid = el.dataset.infraAdoptEx;
      const nid = el.dataset.infraAdoptNode;
      const nh = (appState.nodeHub.nodes || []).find((n) => n.node_id === nid);
      const ex = [...(nh?.configured_executors || []), ...(nh?.executors || [])].find((x) => x.agent_id === wid);
      if (ex) {
        await addLiveExecutorToCanvas(ex, nh || { node_id: nid }, { closeModal: false });
        appState.selection = { type: "card", id: wid };
        renderAll({ forceInspector: true });
      }
    });
  });

  nodeLayer.querySelectorAll("[data-infra-slot-env]").forEach((el) => {
    el.addEventListener("mousedown", (e) => e.stopPropagation());
    el.addEventListener("click", (e) => {
      e.stopPropagation();
      appState.selection = { type: "card", id: el.dataset.infraSlotEnv };
      renderCanvas();
      renderInspector();
    });
  });

  nodeLayer.querySelectorAll("[data-infra-add-agent]").forEach((btn) => {
    btn.addEventListener("mousedown", (e) => e.stopPropagation());
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const nid = btn.dataset.infraAddAgent || "";
      if (nid) {
        appState.nodeHub.selectedNodeId = nid;
        openNodeHub("executors");
        return;
      }
      addNewCard("agent", { workerNodeId: nid, placeOnProject: false });
    });
  });

  nodeLayer.querySelectorAll("[data-infra-add-local-env]").forEach((btn) => {
    btn.addEventListener("mousedown", (e) => e.stopPropagation());
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      addNewCard("env", { workerNodeId: btn.dataset.infraAddLocalEnv || "", envType: "local", placeOnProject: false });
    });
  });

  nodeLayer.querySelectorAll("[data-infra-add-remote-env]").forEach((btn) => {
    btn.addEventListener("mousedown", (e) => e.stopPropagation());
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      addNewCard("env", { workerNodeId: btn.dataset.infraAddRemoteEnv || "", envType: "ssh", placeOnProject: false });
    });
  });

  nodeLayer.querySelectorAll("[data-infra-pair-btn]").forEach((btn) => {
    btn.addEventListener("mousedown", (e) => e.stopPropagation());
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      appState.selection = { type: "infra_host", hostKey: "host:broker-local", nodeId: "" };
      renderCanvas();
      renderInspector();
    });
  });

  nodeLayer.querySelectorAll("[data-infra-diag-btn]").forEach((btn) => {
    btn.addEventListener("mousedown", (e) => e.stopPropagation());
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      const nid = btn.dataset.infraDiagBtn;
      appState.selection = { type: "infra_host", hostKey: `host:worker:${nid}`, nodeId: nid };
      renderCanvas();
      renderInspector();
    });
  });

  // Card drag + click selection
  nodeLayer.querySelectorAll(".graph-node[data-infra-id]").forEach((nodeEl) => {
    const infraId = nodeEl.dataset.infraId;
    nodeEl.addEventListener("mousedown", (e) => {
      if (e.target.classList.contains("port")) return;
      e.stopPropagation();
      if (nodeEl.dataset.infraHost) {
        appState.selection = {
          type: "infra_host",
          hostKey: nodeEl.dataset.infraHost,
          nodeId: nodeEl.dataset.infraNodeId || "",
        };
      } else {
        appState.selection = { type: "card", id: infraId };
      }
      const pos = getInfraNodePos(infraId, parseInt(nodeEl.style.left, 10) || 60, parseInt(nodeEl.style.top, 10) || 80);
      appState.draggingCard = {
        isInfra: true,
        nodeId: infraId,
        startMouseX: e.clientX,
        startMouseY: e.clientY,
        origX: pos.x,
        origY: pos.y,
        moved: false,
      };
      renderCanvas();
      renderInspector();
    });

    nodeEl.addEventListener("mouseup", (e) => {
      if (!appState.connecting?.isInfra) return;
      e.stopPropagation();
      finishInfraConnection(infraId);
    });
  });

  nodeLayer.querySelectorAll("[data-infra-port]").forEach((portEl) => {
    portEl.addEventListener("mousedown", (e) => {
      e.stopPropagation();
      const sourceId = portEl.dataset.infraPort;
      const side = portEl.dataset.portSide;
      const geom = getInfraGeometryMap(model).get(sourceId);
      if (!geom) return;
      const sx = side === "right" ? geom.x + geom.w : geom.x;
      const sy = geom.y + geom.h / 2;
      appState.connecting = { isInfra: true, sourceId, sx, sy, currX: sx, currY: sy };
    });
    portEl.addEventListener("mouseup", (e) => {
      if (!appState.connecting?.isInfra) return;
      e.stopPropagation();
      finishInfraConnection(portEl.dataset.infraPort);
    });
  });

  renderInfraEdges(model);
}
