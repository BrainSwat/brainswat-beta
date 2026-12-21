/* Topology Studio · what each Agent receives. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Instructions preview ----------------
 * How each Agent receives its compiled topology (U5). Saving the canvas is all the operator does: an executor gets
 * its block with every task (the Worker writes it into the file its CLI reads in the task's worktree), and a Brain
 * gets its instructions with its session (the Broker puts them into a new session's first message and sends them
 * again with the next turn after a change). A version before that wrote a Brain's block into its working directory,
 * where every other session of the same CLI reads it too; such a file is listed here until its node has removed it.
 */

/** Apply what the nodes answered to the removals asked for; the server's answer carries the new Studio state. */
async function settleInstructionCleanups() {
  const waiting = (appState.data.inventory?.agents || []).some((a) => a.sync_state?.cleanup && !a.sync_state.cleanup.status);
  if (!waiting) return;
  const res = await apiFetch("/api/prompts/cleanup/settle", { method: "POST" });
  if (!res.changed) return;
  const shown = appState.data.active_canvas_id;
  applyFetchedCanvas(res.state);
  if ((appState.data.canvases || []).some((canvas) => canvas.id === shown)) appState.data.active_canvas_id = shown;
  renderAll({ forceInspector: true });
}

async function openSyncModal(onlyAgentIds = null) {
  try {
    await saveNow();
    await settleInstructionCleanups();
    const res = await apiFetch("/api/prompts/preview", {
      method: "POST",
      body: JSON.stringify({ canvas_id: getActiveCanvas().id, agent_ids: onlyAgentIds }),
    });
    const previews = res.previews || [];
    if (previews.length === 0) {
      showToast(t("sync.noAgentsWarn"), "warn");
      return;
    }
    const shown = appState.syncModal.selectedAgentId;
    appState.syncModal.previews = previews;
    appState.syncModal.onlyAgentIds = onlyAgentIds;
    appState.syncModal.selectedAgentId = previews.some((p) => p.agent_id === shown) ? shown : previews[0].agent_id;
    document.getElementById("sync-modal").classList.remove("hidden");
    renderSyncModal();
  } catch (err) {
    showToast(t("sync.previewFailed", { message: err.message }), "error");
  }
}

function syncDeliveryLabel(delivery) {
  if (delivery?.kind === "task_worktree") {
    return delivery.filename ? t("core.deliveryExecFile", { file: delivery.filename }) : t("sync.deliveryExecNoFile");
  }
  if (delivery?.kind === "brain_session") return t("core.deliveryBrainSession");
  return delivery?.label || "";
}

/* An old instruction file, as recorded when it was written, and what its node answered to a removal request. */
function syncOldFileText(oldFile) {
  const params = { path: oldFile.path, node: oldFile.node_id || t("common.unknown") };
  const cleanup = oldFile.cleanup;
  if (!cleanup) return t("sync.oldFile", params);
  if (cleanup.status === "FAILED") return t("sync.oldFileFailed", { ...params, detail: cleanup.detail || "" });
  return t("sync.oldFilePending", params);
}

function renderSyncModal() {
  const { previews, selectedAgentId } = appState.syncModal;
  const listEl = document.getElementById("sync-agent-list");

  listEl.innerHTML = previews
    .map((p) => {
      const active = p.agent_id === selectedAgentId;
      const brain = p.role === "brain";
      return `
        <div class="sync-agent-row ${active ? "active" : ""}" data-preview-agent="${esc(p.agent_id)}">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:4px">
            <span style="color:var(--ink);font-weight:600">${esc(p.agent_name)}</span>
            <span class="pill" style="white-space:nowrap;flex-shrink:0">${esc(brain ? "Brain" : t("inspAgent.roleExecutor"))}</span>
          </div>
          <div class="muted text-xs" style="word-break:break-all">${esc(syncDeliveryLabel(p.delivery))}</div>
          ${p.old_file ? `<div class="text-xs is-warn" style="word-break:break-all;margin-top:4px">${esc(syncOldFileText(p.old_file))}</div>` : ""}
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

  const current = previews.find((p) => p.agent_id === selectedAgentId) || previews[0];
  document.getElementById("sync-preview-meta").textContent = t("sync.previewMeta", {
    label: syncDeliveryLabel(current.delivery),
    direct: current.direct_neighbor_ids.length,
    indirect: current.indirect_neighbor_ids.length,
  });
  document.getElementById("sync-preview-code").textContent = current.compiled_markdown;
  // Offered only while a file is recorded and no removal is under way for it.
  const removable = previews.some((p) => p.old_file && (!p.old_file.cleanup || p.old_file.cleanup.status === "FAILED"));
  document.getElementById("btn-confirm-sync").classList.toggle("hidden", !removable);
}

/** Ask each node to remove the old instruction file recorded for the listed Agents, then show its real answer. */
async function removeOldInstructionFiles() {
  const { previews, onlyAgentIds } = appState.syncModal;
  const agentIds = previews.filter((p) => p.old_file).map((p) => p.agent_id);
  if (agentIds.length === 0) return;
  try {
    await saveNow();
    const res = await apiFetch("/api/prompts/cleanup", { method: "POST", body: JSON.stringify({ agent_ids: agentIds }) });
    const shown = appState.data.active_canvas_id;
    applyFetchedCanvas(res.state);
    if ((appState.data.canvases || []).some((canvas) => canvas.id === shown)) appState.data.active_canvas_id = shown;
    renderAll({ forceInspector: true });
    const sent = res.results.filter((r) => r.outcome === "SENT");
    const tooOld = res.results.filter((r) => r.outcome !== "SENT");
    showToast(
      tooOld.length
        ? t("sync.cleanupNodeTooOld", { sent: sent.length, nodes: [...new Set(tooOld.map((r) => r.node_id))].join(t("chat.listSep")) })
        : t("sync.cleanupSent", { count: sent.length }),
      tooOld.length ? "warn" : "success"
    );
    await openSyncModal(onlyAgentIds);
    // The node answers within seconds; opening the list again applies its answer.
    setTimeout(() => {
      if (!document.getElementById("sync-modal").classList.contains("hidden")) openSyncModal(onlyAgentIds);
    }, 4000);
  } catch (err) {
    showToast(t("sync.cleanupFailed", { message: err.message }), "error");
  }
}
