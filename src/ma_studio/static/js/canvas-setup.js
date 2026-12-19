/* Topology Studio · F61: a canvas is one complete setup (projects, team, environments and the edges between them).
   Copy or delete a canvas, switch a project card to another project, and make a canvas the one that governs a
   project. Classic script sharing the global scope; load order is set in index.html. */

/** A copy of a canvas: the same cards, positions, edges, notes and description. The agents, projects and
 *  environments stay the same inventory entries (no new identities); edges get new IDs. The original is untouched. */
function copyCanvasData(canvas, id, name) {
  const copy = JSON.parse(JSON.stringify(canvas));
  const stamp = Date.now().toString(36);
  copy.id = id;
  copy.name = name;
  copy.edges = (copy.edges || []).map((edge, index) => ({ ...edge, id: `edge-${stamp}-${index}` }));
  return copy;
}

/** Switch a project card on this canvas to another project (F61 ②); changes this canvas only.
 *  Every edge to the old card moves to the new project, except a "hosted-on" edge to an environment left by an older
 *  version: it has no effect, so it is dropped. When the new project already has a card here, the old
 *  card merges into it and edges it already has are not added twice. A per-canvas note written on the old card is
 *  about the old project, so it is cleared. Returns what changed. */
function rebindProjectCard(canvas, fromEntityId, toEntityId) {
  const result = { moved: 0, duplicates: 0, hostingDropped: 0, merged: false, noteCleared: false };
  const fromCard = canvas.cards.find((card) => card.kind === "project" && card.entity_id === fromEntityId);
  if (!fromCard || fromEntityId === toEntityId) return result;
  const toCard = canvas.cards.find((card) => card.entity_id === toEntityId);
  if (toCard) {
    result.merged = true;
    canvas.cards = canvas.cards.filter((card) => card !== fromCard);
  } else {
    result.noteCleared = Boolean(String(fromCard.canvas_prompt_override || "").trim());
    fromCard.entity_id = toEntityId;
    if (result.noteCleared) fromCard.canvas_prompt_override = "";
  }
  const key = (edge) => [edge.source, edge.target, edge.permission, edge.direction || "bidirectional"].join("\n");
  const touches = (edge) => edge.source === fromEntityId || edge.target === fromEntityId;
  const seen = new Set(canvas.edges.filter((edge) => !touches(edge)).map(key));
  const edges = [];
  for (const edge of canvas.edges) {
    if (!touches(edge)) {
      edges.push(edge);
      continue;
    }
    if (edge.permission === "hosted-on") {
      result.hostingDropped += 1;
      continue;
    }
    const moved = {
      ...edge,
      source: edge.source === fromEntityId ? toEntityId : edge.source,
      target: edge.target === fromEntityId ? toEntityId : edge.target,
    };
    if (moved.source === moved.target || seen.has(key(moved))) {
      result.duplicates += 1;
      continue;
    }
    seen.add(key(moved));
    edges.push(moved);
    result.moved += 1;
  }
  canvas.edges = edges;
  return result;
}

function rebindSummary(projectId, result) {
  let text = t("canvasSetup.reboundToast", { id: projectId, moved: result.moved });
  if (result.merged) text += t("canvasSetup.reboundMerged", { count: result.duplicates });
  if (result.hostingDropped) text += t("canvasSetup.reboundHostingDropped", { count: result.hostingDropped });
  if (result.noteCleared) text += t("canvasSetup.reboundNoteCleared");
  return text;
}

/** Registered projects a card can switch to, as <option>s; `exceptId` is the card's current project. */
function rebindProjectOptions(exceptId) {
  return (appState.live.projects || [])
    .filter((project) => project.project_id !== exceptId && !project.archived_at)
    .map((project) => `<option value="${esc(project.project_id)}">${esc(project.project_id)} — ${esc(project.name || "")}</option>`)
    .join("");
}

/** A deep copy of the Studio state to change and save whole; appState.data changes only once the save succeeds. */
function studioStateClone() {
  return JSON.parse(JSON.stringify(appState.data));
}

function closeCanvasSetupModal() {
  document.getElementById("canvas-setup-modal")?.remove();
}

function openCanvasSetupModal({ title, sub, bodyHtml, confirmLabel, onConfirm }) {
  closeCanvasSetupModal();
  const wrap = document.createElement("div");
  wrap.id = "canvas-setup-modal";
  wrap.className = "modal-backdrop";
  wrap.innerHTML = `
    <div class="modal-card" style="max-width:520px">
      <div class="modal-header">
        <div>
          <h2 class="modal-title">${esc(title)}</h2>
          <p class="modal-sub">${esc(sub)}</p>
        </div>
        <button type="button" id="btn-close-canvas-setup" class="btn-icon">✕</button>
      </div>
      <div style="padding:14px 18px;display:flex;flex-direction:column;gap:10px">
        ${bodyHtml}
        <div id="canvas-setup-error" class="muted" style="color:var(--danger-ink);font-size:12px"></div>
      </div>
      <div class="modal-footer">
        <button type="button" id="btn-cancel-canvas-setup" class="btn btn-secondary">${esc(t("canvasSetup.cancel"))}</button>
        <button type="button" id="btn-confirm-canvas-setup" class="btn btn-primary">${esc(confirmLabel)}</button>
      </div>
    </div>`;
  document.body.appendChild(wrap);
  document.getElementById("btn-close-canvas-setup").addEventListener("click", closeCanvasSetupModal);
  document.getElementById("btn-cancel-canvas-setup").addEventListener("click", closeCanvasSetupModal);
  const confirmBtn = document.getElementById("btn-confirm-canvas-setup");
  confirmBtn.addEventListener("click", async () => {
    confirmBtn.disabled = true;
    try {
      await onConfirm(wrap);
      closeCanvasSetupModal();
    } catch (err) {
      document.getElementById("canvas-setup-error").textContent = err.message;
      confirmBtn.disabled = false;
    }
  });
}

/** Copy the active canvas; each project card on the copy can be switched to another project in the same step,
 *  so the copy is saved once, already bound to the right project. */
async function openCopyCanvasModal() {
  const source = getActiveCanvas();
  if (!source) return;
  if (appState.live.connected) await refreshLiveSnapshot({ silent: true }).catch(() => null);
  const projectEntities = new Map((appState.data.inventory.projects || []).map((entity) => [entity.id, entity]));
  const projectCards = source.cards.filter((card) => card.kind === "project" && projectEntities.has(card.entity_id));
  const projectRows = projectCards.map((card) => {
    const entity = projectEntities.get(card.entity_id);
    return `<div class="form-group">
      <label class="form-label">${esc(t("canvasSetup.copyProjectLabel", { name: entity.name || entity.project_id }))}</label>
      <select class="select" data-copy-project-card="${esc(card.entity_id)}">
        <option value="">${esc(t("canvasSetup.copyKeepProject", { id: entity.project_id || entity.name }))}</option>
        ${rebindProjectOptions(entity.project_id)}
      </select>
    </div>`;
  }).join("");
  openCanvasSetupModal({
    title: t("canvasSetup.copyTitle"),
    sub: t("canvasSetup.copySub"),
    confirmLabel: t("canvasSetup.copyConfirm"),
    bodyHtml: `
      <div class="form-group">
        <label class="form-label" for="inp-copy-canvas-name">${esc(t("canvasSetup.copyNameLabel"))}</label>
        <input id="inp-copy-canvas-name" class="input" value="${esc(t("canvasSetup.copyDefaultName", { name: source.name }))}" />
      </div>
      ${projectRows}`,
    onConfirm: async (wrap) => {
      const name = wrap.querySelector("#inp-copy-canvas-name").value.trim();
      if (!name) throw new Error(t("canvasSetup.nameRequired"));
      // Work on the state as it is now (a refresh may have replaced it while the dialog was open) and change
      // nothing locally until the save succeeds, so a failed save leaves no half-made copy behind.
      const next = studioStateClone();
      const current = next.canvases.find((c) => c.id === source.id);
      if (!current) throw new Error(t("canvasSetup.canvasGone"));
      const copy = copyCanvasData(current, `canvas-${Date.now().toString(36)}`, name);
      const notes = [];
      for (const select of wrap.querySelectorAll("select[data-copy-project-card]")) {
        const project = (appState.live.projects || []).find((p) => p.project_id === select.value);
        if (!project) continue;
        const entity = ensureProjectEntity(project, "", next);
        notes.push(rebindSummary(project.project_id, rebindProjectCard(copy, select.dataset.copyProjectCard, entity.id)));
      }
      next.canvases.push(copy);
      next.active_canvas_id = copy.id;
      await saveNow(next);
      appState.viewLayer = "project";
      appState.selection = null;
      appState.focusedRunId = null;
      await refreshLiveSnapshot({ silent: true });
      renderAll({ forceInspector: true });
      showToast([t("canvasSetup.copiedToast", { name }), ...notes].join(" "), "success");
    },
  });
}

/** Projects on this canvas that are on no other canvas: deleting the canvas leaves them without any grant. */
function projectsOnlyOnCanvas(canvasId) {
  const elsewhere = new Set();
  for (const canvas of appState.data.canvases || []) {
    if (canvas.id !== canvasId) getCanvasProjects(canvas).forEach((_, projectId) => elsewhere.add(projectId));
  }
  const canvas = (appState.data.canvases || []).find((c) => c.id === canvasId);
  return [...getCanvasProjects(canvas).keys()].filter((projectId) => !elsewhere.has(projectId));
}

async function deleteActiveCanvas() {
  const canvas = getActiveCanvas();
  if (!canvas) return;
  if ((appState.data.canvases || []).length <= 1) {
    showToast(t("canvasSetup.keepOneCanvas"), "warn");
    return;
  }
  const losing = projectsOnlyOnCanvas(canvas.id);
  const question = [
    t("canvasSetup.deleteConfirm", { name: canvas.name }),
    losing.length ? t("canvasSetup.deleteLosesProjects", { list: losing.join(", ") }) : "",
  ].filter(Boolean).join("\n\n");
  if (!confirm(question)) return;
  try {
    await saveNow();
    const revision = appState.data._computed.revision;
    const res = await apiFetch(`/api/canvases/${encodeURIComponent(canvas.id)}?base_revision=${revision}`, { method: "DELETE" });
    appState.data = res;
  } catch (err) {
    const detail = err.detail && typeof err.detail === "object" ? err.detail : null;
    const message = detail?.code === "unfinished_runs"
      ? t("canvasSetup.deleteBlockedRuns", {
        list: Object.entries(detail.projects || {}).map(([projectId, runs]) => `${projectId} (${runs.join(", ")})`).join("; "),
      })
      : detail?.code === "last_canvas"
        ? t("canvasSetup.keepOneCanvas")
        : t("canvasSetup.deleteFailed", { message: err.message });
    showToast(message, "error");
    return;
  }
  appState.viewLayer = "project";
  appState.selection = null;
  appState.focusedRunId = null;
  appState.live.selectedTaskDetail = null;
  await refreshLiveSnapshot({ silent: true });
  renderAll({ forceInspector: true });
  // Projects the deleted canvas alone held are on no canvas now: say where they can be put back, archived or deleted.
  const stranded = losing.filter((projectId) => !(appState.data.canvases || []).some((c) => getCanvasProjects(c).has(projectId)));
  showToast(
    t("canvasSetup.deletedToast", { name: canvas.name })
      + (stranded.length ? t("canvasSetup.deletedStranded", { count: stranded.length }) : ""),
    "success",
  );
}

/** The project inspector's "switch to another project": this card on this canvas only. */
async function openRebindProjectModal(entity, canvas) {
  if (appState.live.connected) await refreshLiveSnapshot({ silent: true }).catch(() => null);
  const options = rebindProjectOptions(entity.project_id);
  if (!options) {
    showToast(t("canvasSetup.rebindNoProjects"), "warn");
    return;
  }
  // Switching the project's only card leaves it on no canvas: no agent can receive its tasks any more.
  const stranded = Boolean(entity.project_id) && !(appState.data.canvases || []).some(
    (other) => other.id !== canvas.id && getCanvasProjects(other).has(entity.project_id),
  );
  openCanvasSetupModal({
    title: t("canvasSetup.rebindTitle", { name: entity.name || entity.project_id }),
    sub: t("canvasSetup.rebindSub"),
    confirmLabel: t("canvasSetup.rebindConfirm"),
    bodyHtml: `<div class="form-group">
      <label class="form-label" for="sel-rebind-project">${esc(t("canvasSetup.rebindTargetLabel"))}</label>
      <select id="sel-rebind-project" class="select">${options}</select>
    </div>
    ${stranded ? `<div class="muted" role="status" style="color:var(--warn-ink);font-size:12px">${esc(t("canvasSetup.rebindStrandedWarn", { id: entity.project_id }))}</div>` : ""}`,
    onConfirm: async (wrap) => {
      const projectId = wrap.querySelector("#sel-rebind-project").value;
      const project = (appState.live.projects || []).find((p) => p.project_id === projectId);
      if (!project) throw new Error(t("canvasSetup.rebindNoProjects"));
      const next = studioStateClone();
      const current = next.canvases.find((c) => c.id === canvas.id);
      if (!current?.cards.some((card) => card.entity_id === entity.id)) throw new Error(t("canvasSetup.canvasGone"));
      const target = ensureProjectEntity(project, "", next);
      const result = rebindProjectCard(current, entity.id, target.id);
      await saveNow(next);
      appState.selection = { type: "card", id: target.id };
      await refreshLiveSnapshot({ silent: true });
      renderAll({ forceInspector: true });
      const text = rebindSummary(projectId, result) + (stranded ? t("canvasSetup.rebindStranded", { id: entity.project_id }) : "");
      showToast(text, stranded ? "warn" : "success");
    },
  });
}

/* ---------------- F61 part 2: the canvas that governs a project ---------------- */

function governingSwitchButtonHtml(projectId, canvasId) {
  return `<button type="button" class="btn btn-primary btn-xs" data-governing-switch="${esc(projectId)}" data-canvas-id="${esc(canvasId)}">${esc(t("gov.switchBtn"))}</button>`;
}

/** Under the top bar, in both modes: the selected canvas's projects that it does not govern, each with the switch. */
function renderGoverningBanner() {
  const el = document.getElementById("governing-banner");
  if (!el) return;
  const canvas = getActiveCanvas();
  const infra = appState.studioMode === "build" && appState.viewLayer === "infra";
  const html = (infra ? [] : canvasUngovernedProjects(canvas)).map((governing) => `
    <div class="governing-banner-row" data-governing-project="${esc(governing.projectId)}">
      <span>${esc(governingNoticeText(governing))}</span>
      ${governingSwitchButtonHtml(governing.projectId, canvas.id)}
    </div>`).join("");
  if (el.dataset.html !== html) {
    el.dataset.html = html;
    el.innerHTML = html;
  }
  el.classList.toggle("hidden", !html);
}

/** Why the Broker refused the switch, from the refusal's `code` (its message is English only). */
function governingSwitchErrorText(err, projectId, canvasId) {
  const detail = err?.detail && typeof err.detail === "object" ? err.detail : {};
  const sep = t("chat.listSep");
  if (detail.code === "unfinished_runs") {
    const runs = (detail.runs || []).map((runId) => {
      const title = (appState.live.mappedRuns || []).find((run) => run.id === runId)?.title;
      return title ? `${title} (${runId})` : runId;
    });
    return t("gov.refusedRuns", { project: projectId, runs: runs.join(sep) });
  }
  if (detail.code === "brain_turn_running") {
    const brains = (detail.brains || []).map(
      (brainId) => (appState.live.brains || []).find((brain) => brain.brain_id === brainId)?.name || brainId,
    );
    return t("gov.refusedBrainTurn", { project: projectId, brains: brains.join(sep) });
  }
  if (detail.code === "project_not_on_canvas") {
    return t("gov.refusedNotOnCanvas", { project: projectId, canvas: canvasDisplayName(canvasId) });
  }
  if (detail.code === "canvas_does_not_compile") return t("gov.refusedNoCompile", { canvas: canvasDisplayName(canvasId) });
  return t("gov.switchFailed", { message: err?.message || "" });
}

/** What a switch did, from the Broker's answer: the canvas that governs now and each Brain instruction file that was
 *  sent, could not be sent, or still needs the operator's Sync. `warn` when something is left to do. */
function governingSwitchedResult(res) {
  const files = res.brain_files || [];
  const names = (outcome) => files.filter((file) => file.outcome === outcome)
    .map((file) => file.agent_name || file.agent_id).join(t("chat.listSep"));
  const [sent, notSent, needsUpdate] = [names("SENT"), names("NOT_SENT"), names("NEEDS_UPDATE")];
  const parts = [t("gov.switched", { project: res.project_id, canvas: canvasDisplayName(res.canvas_id) })];
  if (!files.length) parts.push(t("gov.filesUnchanged"));
  if (sent) parts.push(t("gov.filesSent", { names: sent }));
  if (notSent) parts.push(t("gov.filesNotSent", { names: notSent }));
  if (needsUpdate) parts.push(t("gov.filesNeedUpdate", { names: needsUpdate }));
  return { text: parts.join(""), warn: Boolean(notSent || needsUpdate) };
}

/** "Use this canvas": make `canvasId` the canvas that governs the project. The Broker decides; its answer carries
 *  the new Studio state (a new revision), which replaces the one shown so the next save does not conflict. */
async function switchGoverningCanvas(projectId, canvasId, btn = null) {
  if (btn) btn.disabled = true;
  let res;
  try {
    await flushCanvasSave();
    res = await apiFetch(`/api/projects/${encodeURIComponent(projectId)}/governing-canvas`, {
      method: "POST",
      body: JSON.stringify({ canvas_id: canvasId }),
    });
  } catch (err) {
    if (btn) btn.disabled = false;
    showToast(governingSwitchErrorText(err, projectId, canvasId), "error");
    return false;
  }
  // Keep showing the canvas the operator is on (a phone in build mode does not store that choice).
  const shown = appState.data.active_canvas_id;
  applyFetchedCanvas(res.state);
  if ((res.state.canvases || []).some((canvas) => canvas.id === shown)) appState.data.active_canvas_id = shown;
  const result = governingSwitchedResult(res);
  showToast(result.text, result.warn ? "warn" : "success");
  renderAll({ forceInspector: true });
  await refreshLiveSnapshot({ silent: true });
  if (typeof syncChatData === "function") await syncChatData({ force: true });
  return true;
}
