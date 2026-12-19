/* Topology Studio · 同步 Prompt modal. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Sync Modal ----------------
 * Where each Agent receives its compiled topology (U5). Executors get it with every task: the Worker writes it
 * into the file their CLI reads in the task's worktree, so saving the canvas is enough. A Brain works in its own
 * directory; this modal asks the Brain's node to write it there and shows the node's real result.
 */

const DIAG_STATUS_LABELS = {
  get PENDING() { return t("sync.diag.PENDING"); },
  get RUNNING() { return t("sync.diag.RUNNING"); },
  get PASSED() { return t("sync.diag.PASSED"); },
  get FAILED() { return t("sync.diag.FAILED"); },
};

async function openSyncModal(onlyAgentIds = null) {
  try {
    await saveNow();
    const res = await apiFetch("/api/prompts/preview", {
      method: "POST",
      body: JSON.stringify({ canvas_id: getActiveCanvas().id, agent_ids: onlyAgentIds }),
    });
    const previews = res.previews || [];
    if (previews.length === 0) {
      showToast(t("sync.noAgentsWarn"), "warn");
      return;
    }
    appState.syncModal.previews = previews;
    appState.syncModal.diagResults = {};
    appState.syncModal.checkedIds = new Set(
      previews.filter((p) => p.role === "brain" && !p.delivery.problem && p.has_changes).map((p) => p.agent_id)
    );
    appState.syncModal.selectedAgentId = previews[0].agent_id;
    document.getElementById("sync-modal").classList.remove("hidden");
    renderSyncModal();
    refreshSyncDiagResults();
  } catch (err) {
    showToast(t("sync.previewFailed", { message: err.message }), "error");
  }
}

/** Read the node's result for each Brain's last write (never assume it succeeded). */
async function refreshSyncDiagResults() {
  const previews = appState.syncModal.previews || [];
  await Promise.all(
    previews
      .filter((p) => p.last_sent?.diag_id)
      .map(async (p) => {
        try {
          const diag = await apiFetch(`/api/live/diagnostics/${encodeURIComponent(p.last_sent.diag_id)}`);
          appState.syncModal.diagResults[p.agent_id] = diag;
        } catch (err) {
          appState.syncModal.diagResults[p.agent_id] = { error: err.message };
        }
      })
  );
  if (!document.getElementById("sync-modal").classList.contains("hidden")) renderSyncModal();
}

function syncLastWriteText(p) {
  if (!p.last_sent) return t("sync.notWrittenYet");
  const diag = appState.syncModal.diagResults?.[p.agent_id];
  if (!diag) return t("sync.readingNodeResult");
  if (diag.error) return t("sync.readResultFailed", { error: diag.error });
  const label = DIAG_STATUS_LABELS[diag.status] || diag.status || t("common.unknown");
  const detail = (diag.result?.checks || [])[0]?.detail || "";
  return `${label}（${p.last_sent.node_id} · ${formatBrainLastSeen(p.last_sent.sent_at) || p.last_sent.sent_at}）${detail && diag.status === "FAILED" ? `：${detail}` : ""}`;
}

/* Where an Agent's block goes and why a Brain's cannot be written, in the interface language. The server sends the
 * facts (kind, file name, directory); its own `label` and `problem` texts are Chinese only (B122). */
function syncDeliveryProblem(delivery) {
  if (!delivery?.problem) return "";
  if (!delivery.filename) return t("sync.problemNoFile");
  if (!delivery.directory) return t("sync.problemNoDir");
  return delivery.problem;
}

function syncDeliveryLabel(delivery) {
  if (delivery?.kind === "task_worktree") {
    return delivery.filename ? t("core.deliveryExecFile", { file: delivery.filename }) : t("sync.deliveryExecNoFile");
  }
  if (delivery?.kind === "brain_directory") {
    return delivery.directory && delivery.filename ? `${delivery.directory}/${delivery.filename}` : t("sync.cannotWrite");
  }
  return delivery?.label || "";
}

/* The server does not send a Brain's block for two reasons: nowhere to write it, or no node known for the Agent. */
function syncNotSentReason(result) {
  const preview = (appState.syncModal.previews || []).find((p) => p.agent_id === result.agent_id);
  return syncDeliveryProblem(preview?.delivery) || t("sync.notSentNoNode");
}

function renderSyncModal() {
  const { previews, selectedAgentId, checkedIds } = appState.syncModal;
  const listEl = document.getElementById("sync-agent-list");

  listEl.innerHTML = previews
    .map((p) => {
      const active = p.agent_id === selectedAgentId;
      const brain = p.role === "brain";
      const canSend = brain && !p.delivery.problem;
      const badge = !brain
        ? `<span class="pill pill-synced" title="${esc(t("sync.writtenWithTaskTitle"))}">${esc(t("sync.writtenWithTask"))}</span>`
        : p.delivery.problem
        ? `<span class="pill pill-warn">${esc(syncDeliveryProblem(p.delivery))}</span>`
        : p.has_changes
        ? `<span class="pill pill-stale">${esc(t("sync.pendingWrite"))}</span>`
        : `<span class="pill pill-synced">${esc(t("sync.matchesCanvas"))}</span>`;
      return `
        <div class="sync-agent-row ${active ? "active" : ""}" data-preview-agent="${esc(p.agent_id)}">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:4px">
            <label class="checkbox-label" style="color:var(--ink);font-weight:600" onclick="event.stopPropagation()">
              <input type="checkbox" data-check-agent="${esc(p.agent_id)}" ${checkedIds.has(p.agent_id) ? "checked" : ""} ${canSend ? "" : "disabled"} />
              <span>${esc(p.agent_name)}</span>
            </label>
            <span class="pill" style="white-space:nowrap;flex-shrink:0">${esc(brain ? "Brain" : t("inspAgent.roleExecutor"))}</span>
          </div>
          <div class="node-pills" style="margin-bottom:4px">${badge}</div>
          <div class="muted text-xs" style="word-break:break-all">${esc(syncDeliveryLabel(p.delivery))}</div>
          ${brain ? `<div class="muted text-xs">${esc(t("sync.lastWritePrefix", { text: syncLastWriteText(p) }))}</div>` : ""}
        </div>
      `;
    })
    .join("");

  listEl.querySelectorAll("[data-preview-agent]").forEach((row) => {
    row.addEventListener("click", () => {
      appState.syncModal.selectedAgentId = row.dataset.previewAgent;
      renderSyncModal();
    });
  });
  listEl.querySelectorAll("[data-check-agent]").forEach((chk) => {
    chk.addEventListener("change", (e) => {
      if (e.target.checked) checkedIds.add(chk.dataset.checkAgent);
      else checkedIds.delete(chk.dataset.checkAgent);
    });
  });

  const current = previews.find((p) => p.agent_id === selectedAgentId) || previews[0];
  document.getElementById("sync-preview-meta").textContent = t("sync.previewMeta", {
    label: syncDeliveryLabel(current.delivery),
    direct: current.direct_neighbor_ids.length,
    indirect: current.indirect_neighbor_ids.length,
  });
  document.getElementById("sync-preview-code").textContent = current.compiled_markdown;
  document.getElementById("btn-confirm-sync").disabled = !previews.some((p) => p.role === "brain" && !p.delivery.problem);
}

async function sendBrainTopology() {
  const selected = Array.from(appState.syncModal.checkedIds);
  if (selected.length === 0) {
    showToast(t("sync.selectBrainWarn"), "warn");
    return;
  }
  try {
    await saveNow();
    const res = await apiFetch("/api/prompts/sync", {
      method: "POST",
      body: JSON.stringify({ canvas_id: getActiveCanvas().id, agent_ids: selected }),
    });
    appState.data = res.state;
    renderAll({ forceInspector: true });
    const sent = res.results.filter((r) => r.outcome === "SENT");
    const notSent = res.results.filter((r) => r.outcome !== "SENT");
    showToast(
      notSent.length
        ? t("sync.partialSentToast", {
            sent: sent.length,
            notSent: notSent.length,
            details: notSent.map((r) => `${r.agent_name}（${syncNotSentReason(r)}）`).join(t("common.semicolonSep")),
          })
        : t("sync.allSentToast", { count: sent.length }),
      notSent.length ? "warn" : "success"
    );
    // Show the node's real result rather than assuming success.
    await openSyncModal(null);
    setTimeout(refreshSyncDiagResults, 4000);
  } catch (err) {
    showToast(t("sync.sendFailed", { message: err.message }), "error");
  }
}
