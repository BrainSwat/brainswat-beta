/* Topology Studio · Projects that are on no canvas, archived projects, and deleting a project for good.
   The list sits in build mode's left palette and appears only when there is such a project. Which projects exist
   comes from the Broker (`project_index` of the live snapshot, archived ones included); whether one is on a canvas
   comes from the canvases shown here, so a card just added or removed counts at once.
   Classic script sharing the global scope; load order is set in index.html. */

/** Projects to list: registered in the Broker and on no canvas, or archived. Each with where it stands. */
function shelfProjects() {
  if (!appState.live.connected || !appState.data) return [];
  const active = getActiveCanvas();
  const placed = new Map();
  for (const canvas of appState.data.canvases || []) {
    for (const projectId of getCanvasProjects(canvas).keys()) {
      placed.set(projectId, [...(placed.get(projectId) || []), canvas.id]);
    }
  }
  return (appState.live.projectIndex || [])
    .map((project) => {
      const canvasIds = placed.get(project.project_id) || [];
      return {
        project,
        archived: Boolean(project.archived_at),
        unplaced: canvasIds.length === 0,
        onActiveCanvas: canvasIds.includes(active?.id),
      };
    })
    .filter((entry) => entry.unplaced || entry.archived);
}

function shelfItemHtml(entry) {
  const { project, archived, unplaced, onActiveCanvas } = entry;
  const id = esc(project.project_id);
  const tags = [unplaced ? t("shelf.tagUnplaced") : "", archived ? t("shelf.tagArchived") : ""].filter(Boolean);
  const placeReason = archived ? t("shelf.placeNeedsUnarchive") : "";
  const actions = [
    onActiveCanvas ? "" : `<button type="button" class="btn btn-secondary btn-xs" data-shelf-place="${id}" ${placeReason ? `disabled title="${esc(placeReason)}"` : ""}>${esc(t("shelf.placeBtn"))}</button>`,
    `<button type="button" class="btn btn-secondary btn-xs" data-shelf-archive="${id}" data-archived="${archived ? "false" : "true"}">${esc(archived ? t("run.menuUnarchive") : t("run.menuArchive"))}</button>`,
    `<button type="button" class="btn btn-danger btn-xs" ${projectDeleteButtonAttrs(project)}>${esc(t("shelf.deleteBtn"))}</button>`,
  ].join("");
  return `<div class="shelf-item" data-shelf-project="${id}">
    <div class="shelf-name" title="${esc(project.name || project.project_id)}">${esc(project.name || project.project_id)}</div>
    <div class="shelf-meta"><span class="shelf-id" title="${id}">${id}</span>${tags.map((tag) => `<span class="shelf-tag">${esc(tag)}</span>`).join("")}</div>
    <div class="shelf-actions">${actions}</div>
    ${archived ? "" : `<div class="shelf-note">${esc(t("shelf.deleteNeedsArchive"))}</div>`}
  </div>`;
}

function projectShelfHtml(entries) {
  if (!entries.length) return "";
  return `<div class="palette-divider"></div>
    <div class="shelf-title">${esc(t("shelf.title"))}</div>
    ${entries.map(shelfItemHtml).join("")}`;
}

/** The list in the left palette; without such a project it is not there at all. */
function renderProjectShelf() {
  const el = document.getElementById("project-shelf");
  if (!el) return;
  const html = isCanvasLayoutLocked() ? "" : projectShelfHtml(shelfProjects());
  if (el.dataset.html !== html) {
    el.dataset.html = html;
    el.innerHTML = html;
  }
  el.classList.toggle("hidden", !html);
}

function shelfProject(projectId) {
  return (appState.live.projectIndex || []).find((project) => project.project_id === projectId) || null;
}

/** "Put on this canvas": the same path as binding an existing project from 「＋ 项目」. */
function shelfPlaceProject(projectId) {
  const project = shelfProject(projectId);
  if (!project || project.archived_at) return;
  placeProjectCard(project);
}

function bindProjectShelf() {
  document.getElementById("project-shelf")?.addEventListener("click", (event) => {
    const button = event.target.closest?.("button");
    if (!button || button.disabled) return;
    if (button.dataset.shelfPlace) shelfPlaceProject(button.dataset.shelfPlace);
    else if (button.dataset.shelfArchive) archiveLiveProject(button.dataset.shelfArchive, button.dataset.archived === "true");
    else if (button.dataset.projectDelete) openDeleteProjectModal(button.dataset.projectDelete);
  });
}

/* ---------------- Deleting a project ---------------- */

/** One thing that stops the deletion, in the operator's language, from the Broker's `code`. */
function projectDeletionBlockerText(blocker) {
  const sep = t("chat.listSep");
  const params = {
    runs: (blocker.runs || []).join(sep),
    tasks: (blocker.tasks || []).join(sep),
    count: blocker.count || 0,
    kinds: (blocker.kinds || []).join(sep),
    brains: (blocker.brains || []).map(
      (brainId) => (appState.live.brains || []).find((brain) => brain.brain_id === brainId)?.name || brainId,
    ).join(sep),
  };
  const key = `shelf.blocker.${blocker.code}`;
  const text = t(key, params);
  return text === key ? blocker.message || blocker.code : text;
}

/** What the confirmation shows: what goes (counts and names), what stays on Worker nodes, and what stops it now. */
function projectDeletionPreviewHtml(preview) {
  const counts = preview.counts || {};
  const repo = preview.repository || {};
  const sep = t("chat.listSep");
  const lines = [
    t("shelf.previewRecords", { runs: counts.runs || 0, tasks: counts.tasks || 0, conversations: counts.conversations || 0, messages: counts.messages || 0 }),
    repo.exists
      ? t(repo.size_bytes == null ? "shelf.previewRepoNoSize" : "shelf.previewRepo", { path: repo.path, size: pdBytes(repo.size_bytes) })
      : t("shelf.previewRepoMissing"),
    (preview.canvases || []).length
      ? t("shelf.previewCanvases", { names: preview.canvases.map((canvas) => canvas.name || canvas.id).join(sep) })
      : t("shelf.previewNoCanvases"),
    (preview.brains || []).length
      ? t("shelf.previewBrains", { names: preview.brains.map((brain) => brain.name || brain.brain_id).join(sep) })
      : "",
  ].filter(Boolean);
  const blockers = (preview.blockers || []).map(projectDeletionBlockerText);
  return `
    <ul class="delete-preview-list">${lines.map((line) => `<li>${esc(line)}</li>`).join("")}</ul>
    <div class="delete-preview-kept">${esc(t("shelf.previewKept"))}</div>
    ${blockers.length ? `<div class="delete-preview-blocked" role="alert">
      <div>${esc(t("shelf.previewBlocked"))}</div>
      <ul class="delete-preview-list">${blockers.map((line) => `<li>${esc(line)}</li>`).join("")}</ul>
    </div>` : ""}`;
}

/** The toast after a deletion: what went, and any directory the Broker could not remove. */
function projectDeletedResult(res) {
  const leftovers = (res.leftovers || []).map((left) => left.path);
  const parts = [t("shelf.deletedToast", { name: res.name || res.project_id })];
  if (leftovers.length) parts.push(t("shelf.deletedLeftovers", { paths: leftovers.join(t("chat.listSep")) }));
  return { text: parts.join(""), warn: leftovers.length > 0 };
}

function projectDeleteErrorText(err) {
  const detail = err?.detail && typeof err.detail === "object" ? err.detail : {};
  if (detail.code === "deletion_blocked") {
    return t("shelf.deleteRefused", { reasons: (detail.blockers || []).map(projectDeletionBlockerText).join(t("shelf.reasonSep")) });
  }
  return t("shelf.deleteFailed", { message: err?.message || "" });
}

/** Ask the Broker what a deletion would remove, show it, and delete only after the operator typed the project ID. */
async function openDeleteProjectModal(projectId) {
  let preview;
  try {
    await flushCanvasSave();
    preview = await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/deletion`, { cache: "no-store" });
  } catch (err) {
    showToast(t("shelf.deleteFailed", { message: err.message }), "error");
    return;
  }
  openCanvasSetupModal({
    title: t("shelf.deleteTitle", { name: preview.name || projectId }),
    sub: t("shelf.deleteSub"),
    confirmLabel: t("shelf.deleteConfirm"),
    bodyHtml: `${projectDeletionPreviewHtml(preview)}
      <div class="form-group">
        <label class="form-label" for="inp-delete-project-id">${esc(t("shelf.typeIdLabel", { id: projectId }))}</label>
        <input id="inp-delete-project-id" class="input" autocomplete="off" spellcheck="false" ${preview.can_delete ? "" : "disabled"} />
      </div>`,
    onConfirm: async () => {
      let res;
      try {
        res = await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/delete`, {
          method: "POST",
          body: JSON.stringify({ project_id: projectId }),
        });
      } catch (err) {
        throw new Error(projectDeleteErrorText(err));
      }
      // The Broker took the project out of the Studio state (a new revision): show that state, not the one held here.
      const shown = appState.data.active_canvas_id;
      applyFetchedCanvas(await apiFetch("/api/state"));
      if ((appState.data.canvases || []).some((canvas) => canvas.id === shown)) appState.data.active_canvas_id = shown;
      appState.selection = null;
      appState.live.projectIndex = (appState.live.projectIndex || []).filter((project) => project.project_id !== projectId);
      const result = projectDeletedResult(res);
      showToast(result.text, result.warn ? "warn" : "success");
      renderAll({ forceInspector: true });
      await refreshLiveSnapshot({ silent: true });
      if (typeof syncChatData === "function") await syncChatData({ force: true });
    },
  });
  const confirmBtn = document.getElementById("btn-confirm-canvas-setup");
  const input = document.getElementById("inp-delete-project-id");
  confirmBtn.classList.replace("btn-primary", "btn-danger");
  confirmBtn.disabled = true;
  input.addEventListener("input", () => {
    confirmBtn.disabled = !preview.can_delete || input.value.trim() !== projectId;
  });
}
