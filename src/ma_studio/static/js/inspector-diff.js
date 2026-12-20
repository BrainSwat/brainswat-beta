/* Topology Studio · Task inspector file diff viewer (F26). Classic script sharing the global scope; load order is set in index.html. */

const DIFF_STATUS_TITLES = {
  get A() { return t("diff.status.A"); },
  get M() { return t("diff.status.M"); },
  get D() { return t("diff.status.D"); },
  get R() { return t("diff.status.R"); },
  get C() { return t("diff.status.C"); },
  get T() { return t("diff.status.T"); },
};

const taskDiffState = {
  key: null,
  open: false,
  loading: false,
  data: null,
  error: null,
  expandedPaths: new Set(),
  requestSeq: 0,
};

function taskDiffKey(projectId, taskId, attemptNo) {
  return `${projectId || ""}|${taskId || ""}|${attemptNo ?? ""}`;
}

function resetTaskDiffState() {
  taskDiffState.requestSeq += 1;
  taskDiffState.key = null;
  taskDiffState.open = false;
  taskDiffState.loading = false;
  taskDiffState.data = null;
  taskDiffState.error = null;
  taskDiffState.expandedPaths.clear();
}

function classifyDiffLine(line) {
  if (line.startsWith("@@")) return "diff-line-hunk";
  if (line.startsWith("+") && !line.startsWith("+++ ")) return "diff-line-add";
  if (line.startsWith("-") && !line.startsWith("--- ")) return "diff-line-del";
  if (
    line.startsWith("diff --git ") ||
    line.startsWith("index ") ||
    line.startsWith("--- ") ||
    line.startsWith("+++ ") ||
    line.startsWith("new file ") ||
    line.startsWith("deleted file ") ||
    line.startsWith("rename ") ||
    line.startsWith("similarity ") ||
    line.startsWith("old mode ") ||
    line.startsWith("new mode ")
  ) {
    return "diff-line-meta";
  }
  return "diff-line-ctx";
}

function renderTaskDiffPatchHtml(patch) {
  const raw = String(patch ?? "");
  const lines = raw.split(/\r?\n/);
  if (lines.length > 0 && lines[lines.length - 1] === "") {
    lines.pop();
  }
  const body = lines
    .map((line) => `<span class="diff-line ${classifyDiffLine(line)}">${esc(line)}</span>`)
    .join("");
  return `<pre class="tdiff-patch">${body}</pre>`;
}

function renderTaskDiffFileHtml(file) {
  const path = String(file?.path ?? "");
  const status = String(file?.status ?? "M");
  const statusTitle = DIFF_STATUS_TITLES[status] || status;
  const statusCls = /^[A-Z]$/.test(status) ? `tdiff-status-${status}` : "tdiff-status-other";
  const additions = Number(file?.additions ?? 0);
  const deletions = Number(file?.deletions ?? 0);
  const isOpen = taskDiffState.expandedPaths.has(path);

  let patchBody = "";
  if (file?.truncated) {
    patchBody = `<div class="tdiff-truncated">${esc(t("diff.truncated"))}</div>`;
    if (file.patch) {
      patchBody += renderTaskDiffPatchHtml(file.patch);
    }
  } else if (!file?.patch) {
    patchBody = `<div class="muted text-xs tdiff-empty-patch">${esc(t("diff.emptyPatch"))}</div>`;
  } else {
    patchBody = renderTaskDiffPatchHtml(file.patch);
  }

  return `
    <details class="tdiff-file" data-diff-path="${esc(path)}" ${isOpen ? "open" : ""}>
      <summary class="tdiff-file-summary">
        <span class="tdiff-path" title="${esc(path)}">${esc(path)}</span>
        <span class="tdiff-sep">·</span>
        <span class="tdiff-status ${statusCls}" title="${esc(statusTitle)}">${esc(status)}</span>
        <span class="tdiff-sep">·</span>
        <span class="tdiff-stat"><span class="tdiff-add">+${esc(additions)}</span>/<span class="tdiff-del">-${esc(deletions)}</span></span>
      </summary>
      <div class="tdiff-file-body">${fileKindOf(path) !== "other" || !file?.patch ? `<button type="button" class="btn btn-secondary btn-xs tdiff-preview" data-tdiff-preview="${esc(path)}">${esc(t(fileKindOf(path) === "other" ? "files.openBtn" : "files.previewBtn"))}</button>` : ""}${patchBody}</div>
    </details>
  `;
}

function renderTaskDiffBodyHtml(key) {
  if (!taskDiffState.open || taskDiffState.key !== key) return "";
  if (taskDiffState.loading) {
    return `<div class="muted text-xs tdiff-loading">${esc(t("diff.loading"))}</div>`;
  }
  if (taskDiffState.error) {
    return `<div class="tdiff-error">${esc(taskDiffState.error)}</div>`;
  }
  const data = taskDiffState.data;
  if (!data) return "";

  const files = Array.isArray(data.files) ? data.files : [];
  const totalFiles = Number(data.total_files ?? files.length);
  const truncatedBanner = data.truncated
    ? `<div class="tdiff-truncated">${esc(t("diff.truncated"))}${
        files.length < totalFiles ? esc(t("diff.truncatedPartial", { shown: files.length, total: totalFiles })) : ""
      }</div>`
    : "";

  // B107 ③: the task branch was cleaned up; say what the diff was read from instead.
  const sourceNote = data.source === "merge_commit" || data.source === "head_commit"
    ? `<div class="muted text-xs tdiff-source">${esc(t(data.source === "merge_commit" ? "diff.sourceMerge" : "diff.sourceHead"))}</div>`
    : "";

  if (files.length === 0) {
    return `${sourceNote}${truncatedBanner}<div class="muted text-xs">${esc(t("diff.noFiles"))}</div>`;
  }

  const summaryText =
    files.length < totalFiles
      ? t("diff.shownPartial", { shown: files.length, total: totalFiles })
      : t("diff.totalFiles", { total: totalFiles });

  return `
    <div class="muted text-xs tdiff-meta">${esc(summaryText)}</div>
    ${sourceNote}
    ${truncatedBanner}
    <div class="tdiff-list">
      ${files.map((file) => renderTaskDiffFileHtml(file)).join("")}
    </div>
  `;
}

function renderTaskDiffCardHtml(projectId, taskId, attemptNo) {
  const key = taskDiffKey(projectId, taskId, attemptNo);
  const isOpen = taskDiffState.open && taskDiffState.key === key;
  return `
    <div class="info-card" id="tdiff-card" data-diff-key="${esc(key)}">
      <div class="tdiff-head">
        <div class="form-label" style="margin:0">${esc(t("diff.cardTitle"))}${attemptNo != null ? ` <span class="muted">（a${esc(attemptNo)}）</span>` : ""}</div>
        <div class="tdiff-actions">
          ${isOpen ? `<button id="btn-refresh-tdiff" class="btn btn-ghost btn-xs btn-square" type="button" title="${esc(t("run.refreshBtn"))}" aria-label="${esc(t("run.refreshBtn"))}" ${taskDiffState.loading ? "disabled" : ""}>${uiIcon("refresh", 16)}</button>` : ""}
          <button id="btn-toggle-tdiff" class="btn btn-secondary btn-xs" type="button">${esc(isOpen ? t("drawer.diffCollapse") : t("drawer.diffView"))}</button>
        </div>
      </div>
      <div id="tdiff-body" class="tdiff-body${isOpen ? "" : " hidden"}">${renderTaskDiffBodyHtml(key)}</div>
    </div>
  `;
}

async function fetchTaskDiff(taskId, projectId, attemptNo) {
  if (!projectId) {
    throw new Error(t("diff.missingProjectId"));
  }
  const q = new URLSearchParams();
  q.set("project_id", projectId);
  if (attemptNo !== null && attemptNo !== undefined) {
    q.set("attempt_no", String(attemptNo));
  }
  const url = `/api/live/tasks/${encodeURIComponent(taskId)}/diff?${q.toString()}`;
  const res = await fetch(url, {
    cache: "no-store",
    headers: studioHeaders({ Accept: "application/json" }),
  });
  const text = await res.text();
  let payload = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = null;
    }
  }
  if (!res.ok) {
    if (payload && payload.detail && payload.detail.code === "branch_cleaned") {
      throw new Error(t("diff.branchCleaned"));  // B107 ③
    }
    const reason =
      (payload && (payload.error || (typeof payload.detail === "string" ? payload.detail : ""))) ||
      (text && text.length < 300 ? text : "") ||
      `HTTP ${res.status}`;
    throw new Error(reason);
  }
  if (!payload || typeof payload !== "object" || !Array.isArray(payload.files)) {
    throw new Error(t("diff.invalidResponse"));
  }
  return payload;
}

function updateTaskDiffCardDom(projectId, taskId, attemptNo) {
  const existing = document.getElementById("tdiff-card");
  if (!existing) return;
  const key = taskDiffKey(projectId, taskId, attemptNo);
  if (existing.dataset.diffKey !== key) return;
  const tpl = document.createElement("template");
  tpl.innerHTML = renderTaskDiffCardHtml(projectId, taskId, attemptNo).trim();
  const next = tpl.content.firstElementChild;
  if (!next) return;
  existing.replaceWith(next);
  bindTaskDiffCard(projectId, taskId, attemptNo);
}

async function loadAndShowTaskDiff(projectId, taskId, attemptNo) {
  const key = taskDiffKey(projectId, taskId, attemptNo);
  const seq = ++taskDiffState.requestSeq;
  taskDiffState.key = key;
  taskDiffState.open = true;
  taskDiffState.loading = true;
  taskDiffState.data = null;
  taskDiffState.error = null;
  taskDiffState.expandedPaths.clear();
  updateTaskDiffCardDom(projectId, taskId, attemptNo);

  try {
    const data = await fetchTaskDiff(taskId, projectId, attemptNo);
    if (seq !== taskDiffState.requestSeq || !taskDiffState.open || taskDiffState.key !== key) return;
    taskDiffState.loading = false;
    taskDiffState.data = data;
    taskDiffState.error = null;
  } catch (err) {
    if (seq !== taskDiffState.requestSeq || !taskDiffState.open || taskDiffState.key !== key) return;
    taskDiffState.loading = false;
    taskDiffState.data = null;
    taskDiffState.error = err?.message || t("diff.loadFailed");
  }
  updateTaskDiffCardDom(projectId, taskId, attemptNo);
}

function bindTaskDiffCard(projectId, taskId, attemptNo) {
  const card = document.getElementById("tdiff-card");
  if (!card) return;
  const key = taskDiffKey(projectId, taskId, attemptNo);

  const toggleBtn = card.querySelector("#btn-toggle-tdiff");
  if (toggleBtn) {
    toggleBtn.addEventListener("click", () => {
      if (taskDiffState.open && taskDiffState.key === key) {
        resetTaskDiffState();
        updateTaskDiffCardDom(projectId, taskId, attemptNo);
      } else {
        loadAndShowTaskDiff(projectId, taskId, attemptNo);
      }
    });
  }

  const refreshBtn = card.querySelector("#btn-refresh-tdiff");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", () => {
      loadAndShowTaskDiff(projectId, taskId, attemptNo);
    });
  }

  card.querySelectorAll("[data-tdiff-preview]").forEach((button) => {
    button.addEventListener("click", () => {
      const list = taskFileSources(projectId, taskId, attemptNo, taskDiffState.data?.files);
      const source = list.find((item) => item.path === button.dataset.tdiffPreview);
      if (source) openFileViewer(source, list);
    });
  });

  card.querySelectorAll("details.tdiff-file").forEach((detailsEl) => {
    detailsEl.addEventListener("toggle", () => {
      const path = detailsEl.dataset.diffPath;
      if (!path) return;
      if (detailsEl.open) taskDiffState.expandedPaths.add(path);
      else taskDiffState.expandedPaths.delete(path);
    });
  });
}
