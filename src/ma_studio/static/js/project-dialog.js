/* Topology Studio · Project card dialog. Classic script sharing the global scope; load order is set in index.html. */

/* ---------------- Project card dialog (F1) ---------------- */

/** Failures where pushing the same previewed commit again can work: the node went silent, the network or git failed,
 *  or the Broker could not adopt it. Any other refusal (the directory changed, moved, grew past the limit...) needs a
 *  new preview first. */
const PD_RETRY_SAME_COMMIT = new Set(["no_answer", "adopt_failed", "git_error"]);

function pdCanRetrySameCommit(result) {
  const code = result?.refusal?.code;
  return !code || PD_RETRY_SAME_COMMIT.has(code);
}

/** Ask the node again for the same directory and commit as the import that failed (B129). */
async function retryNodeImport(projectId, button) {
  const op = (appState.live.projects || []).find((p) => p.project_id === projectId)?.node_import;
  if (!op) return;
  if (button) button.disabled = true;
  try {
    await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/import`, {
      method: "POST",
      body: JSON.stringify({ node_id: op.node_id, path: op.path, commit: op.commit, branch: op.branch || "main" }),
    });
    showToast(t("pd.importRetried", { node: op.node_id }), "success");
  } catch (err) {
    showToast(t("pd.importRetryFailed", { message: err.message }), "error");
  }
  await refreshLiveSnapshot({ silent: true });
  renderAll({ forceInspector: true });
}

/** The inspector's line about the project's code while it has none (B129); a failed import shows why and the next
 *  step: the same push again, or a new preview of that directory into this project. */
function projectCodeStateHtml(projectId) {
  const state = projectCodeState(projectId);
  if (!state) return "";
  const failed = state.tone === "fault";
  const reason = failed ? pdRefusalText(state.op.result) : "";
  const action = state.upstream ? `<button type="button" class="btn btn-secondary btn-xs" data-code-state-action="refetch">${esc(t("upstream.refetchBtn"))}</button>`
    : !failed ? ""
    : pdCanRetrySameCommit(state.op.result)
      ? `<button type="button" class="btn btn-secondary btn-xs" data-code-state-action="retry">${esc(t("pd.retryNodeImport"))}</button>`
      : `<button type="button" class="btn btn-secondary btn-xs" data-code-state-action="repreview">${esc(t("pd.repreviewNodeImport"))}</button>`;
  return `<div class="project-code-state${state.tone ? ` is-${state.tone}` : ""}" id="project-code-state" data-project-id="${esc(projectId)}" role="status">
    <div>${esc(state.text)}</div>
    ${reason ? `<div class="muted text-xs">${esc(reason)}</div>` : ""}${action}
  </div>`;
}

function bindProjectCodeStateActions() {
  const box = document.getElementById("project-code-state");
  if (!box) return;
  const projectId = box.dataset.projectId;
  box.querySelector("[data-code-state-action='retry']")?.addEventListener("click", (event) => retryNodeImport(projectId, event.currentTarget));
  box.querySelector("[data-code-state-action='refetch']")?.addEventListener("click", (event) => retryUpstreamImport(projectId, event.currentTarget));
  box.querySelector("[data-code-state-action='repreview']")?.addEventListener("click", () => {
    const op = (appState.live.projects || []).find((p) => p.project_id === projectId)?.node_import;
    if (op) openProjectCardModal({ nodeId: op.node_id, path: op.path, projectId });
  });
}

/** While the operator types in the inspector it is not re-rendered; keep this one line current anyway. */
function patchProjectCodeState() {
  const box = document.getElementById("project-code-state");
  if (!box) return;
  box.outerHTML = projectCodeStateHtml(box.dataset.projectId) || "";
  bindProjectCodeStateActions();
}

/** The branch name a node import is filed under: the directory's checked-out branch when it is a valid name, else
 *  "main". It names the staging ref, and a project created by this import takes it as its protected branch (the one
 *  「合入 <分支>」 targets), as the import branch typed in the other modes does. */
function pdImportBranchName(headBranch) {
  const name = String(headBranch || "");
  return /^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$/.test(name) && !name.includes("..") && !name.endsWith(".lock") && !name.endsWith("/")
    ? name : "main";
}

/** B129: what the confirm button's neighbour says about independent repositories inside the previewed directory
 *  (their code is not imported), and the subdirectories that could be imported instead, as paths on the node in
 *  the separator the operator typed. Null when there are none. */
function pdNestedHint(shown) {
  const preview = shown?.preview || {};
  const nested = preview.nested_repos || [];
  if (!nested.length) return null;
  const base = String(shown.path || "");
  const sep = base.includes("\\") && !base.includes("/") ? "\\" : "/";
  return {
    text: t(preview.source === "git" ? "pd.preview.nestedGit" : "pd.preview.nested", {
      n: preview.nested_repo_count || nested.length, list: nested.join(t("pd.listSep")),
    }),
    dirs: nested.map((rel) => {
      const parts = String(rel).split("/").filter(Boolean);
      return { rel: parts.join("/"), path: base.replace(/[\\/]+$/, "") + sep + parts.join(sep) };
    }),
  };
}

/** Why the project cannot be deleted from here, or "" when it can: only an archived project is deleted. The Broker
 *  checks the rest (unfinished runs, work in progress) and the confirmation shows what it found. */
function projectDeleteDisabledReason(project) {
  return project?.archived_at ? "" : t("shelf.deleteNeedsArchive");
}

/** The attributes of a "delete project" button: which project, and disabled with the reason when it cannot be. */
function projectDeleteButtonAttrs(project) {
  const reason = projectDeleteDisabledReason(project);
  return `data-project-delete="${esc(project.project_id)}"${reason ? ` disabled title="${esc(reason)}"` : ""}`;
}

function projectStatusHtml(entity) {
  // The project binding is fixed once created (branches and task records use the ID); show it, read-only.
  // An archived project is not in the default project list; the index of all projects still has it, so its card
  // can say so and offer to unarchive or delete it.
  const project = (appState.live.projects || []).find((p) => p.project_id === entity.project_id)
    || (appState.live.projectIndex || []).find((p) => p.project_id === entity.project_id);
  let status = appState.live.includeArchived
    ? t("pd.notRegisteredHint")
    : t("pd.notRegisteredOrArchived");
  let archiveBtnHtml = "";
  if (project) {
    const sha = String(project.integration_commit || "").slice(0, 8);
    const source = project.node_source;
    const baseStatus = !project.integration_commit
      ? projectCodeState(project.project_id)?.text || t("pd.awaitingImport")
      : source
        ? t("pd.importedFromNode", { sha, node: source.node_id, path: source.path })
        : t("pd.importedAt", { sha });
    const isArchived = Boolean(project.archived_at);
    status = isArchived ? t("pd.archivedSuffix", { base: baseStatus }) : baseStatus;
    archiveBtnHtml = isArchived
      ? `<button id="btn-archive-project" class="btn btn-secondary btn-xs" style="flex-shrink:0" data-project-id="${esc(project.project_id)}" data-archived="false">${esc(t("pd.unarchiveProjectBtn"))}</button>`
      : `<button id="btn-archive-project" class="btn btn-secondary btn-xs" style="flex-shrink:0" data-project-id="${esc(project.project_id)}" data-archived="true">${esc(t("pd.archiveProjectBtn"))}</button>`;
    archiveBtnHtml += `<button id="btn-delete-project" type="button" class="btn btn-danger btn-xs project-delete-btn" ${projectDeleteButtonAttrs(project)}>${esc(t("pd.deleteProjectBtn"))}</button>`;
  } else if (!appState.live.connected) {
    status = t("pd.brokerDisconnectedStatus");
  }
  return `<div class="form-group"><label class="form-label">${esc(t("pd.brokerProjectLabel"))}</label>
    <div style="display:flex;gap:6px;align-items:center">
      <input class="input" value="${esc(entity.project_id || "")}" disabled style="flex:1" />
      ${archiveBtnHtml}
    </div>
    <div class="muted" style="font-size:11.5px;margin-top:4px">${esc(status)}</div></div>`;
}

function ensureProjectEntity(project, sourcePath = "", data = appState.data) {
  // The Broker project's inventory entry (dir-<project_id>), created from the Broker's record when missing.
  const pid = project.project_id;
  const git = project.config?.git || {};
  let entity = data.inventory.projects.find((d) => d.project_id === pid);
  if (!entity) {
    entity = {
      id: `dir-${pid}`,
      kind: "project",
      name: project.name || pid,
      summary_hint: project.config?.description || t("pd.brokerRegisteredDesc"),
      project_id: pid,
      path: sourcePath,
      git_remote: git.bare_repo_url || "",
      integration_branch: git.integration_branch || "agent/integration",
      protected_branches: git.protected_branches || ["main"],
      worktree_mode: true,
      task_language: defaultTaskLanguage(),
      base_prompt: "",
    };
    data.inventory.projects.push(entity);
  }
  return entity;
}

function placeProjectCard(project, sourcePath = "") {
  // Reuse the Broker project's inventory entry or create it, then place its card.
  const pid = project.project_id;
  const entity = ensureProjectEntity(project, sourcePath);
  const canvas = getActiveCanvas();
  if (!canvas.cards.some((card) => card.entity_id === entity.id)) {
    placeCardOnCanvas(canvas, entity.id, "project");
  }
  appState.selection = { type: "card", id: entity.id };
  appState.inspectorTab = "config";
  scheduleSave();
  renderAll({ forceInspector: true });
  showToast(t("pd.boundToast", { id: pid }), "success");
}

/* F60: import from a directory on a node — the node previews it, the operator confirms, the node pushes it. */
async function pdFillNodes(select, preferred = "") {
  const data = await apiFetch("/api/live/nodes", { cache: "no-store" }).catch(() => null);
  const nodes = (data?.nodes || []).filter((node) => !node.is_embedded);
  select.innerHTML = nodes.length
    ? nodes.map((node) => {
      const online = node.node_status === "ONLINE";
      const label = `${node.node_id}${node.host_os ? ` · ${node.host_os}` : ""}${online ? "" : ` ${t("pd.nodeOffline")}`}`;
      return `<option value="${esc(node.node_id)}"${online ? "" : " disabled"}>${esc(label)}</option>`;
    }).join("")
    : `<option value="">${esc(t("pd.noNodes"))}</option>`;
  const firstOnline = nodes.find((node) => node.node_status === "ONLINE");
  const wanted = nodes.find((node) => node.node_id === preferred && node.node_status === "ONLINE");
  if (wanted || firstOnline) select.value = (wanted || firstOnline).node_id;
}

async function pdWaitForOperation(diagId, onStatus, stillWanted = () => Boolean(document.getElementById("project-dir-modal"))) {
  // Resolves with the finished operation, or null once nobody waits for it (by default: the dialog is closed).
  // The Broker fails an operation the node never answers, so this always ends.
  for (;;) {
    if (!stillWanted()) return null;
    const diag = await apiFetch(`/api/live/diagnostics/${encodeURIComponent(diagId)}`, { cache: "no-store" });
    if (diag.status === "PASSED" || diag.status === "FAILED") return diag;
    onStatus(diag.status);
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
}

function pdBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return `${n} B`;
  const units = ["KB", "MB", "GB"];
  let value = n / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(1)} ${units[unit]}`;
}

const PD_REFUSALS = new Set([
  "not_absolute", "outside_roots", "worker_data", "not_found", "settings_invalid", "over_limit", "no_commits",
  "changed", "git_error", "adopt_failed", "no_answer", "checked_out", "diverged", "kind_changed", "symbolic_ref",
  "in_the_way", "not_fast_forward", "too_wide",
]);

function pdRefusalText(result) {
  const refusal = result?.refusal || {};
  if (!refusal.code && (result?.checks || []).some((c) => /^Unknown diagnostic kind/.test(c.detail || ""))) {
    return t("pd.nodeTooOld"); // a Worker from before this feature
  }
  if (!PD_REFUSALS.has(refusal.code)) return refusal.reason || result?.summary || t("pd.nodeOperationFailed");
  const key = refusal.code === "over_limit" && refusal.git ? "pd.nodeRefusal.over_limit_git" : `pd.nodeRefusal.${refusal.code}`;
  return t(key, {
    ...refusal,
    roots: (refusal.roots || []).join(t("pd.listSep")),
    blocked: (refusal.blocked || []).join(t("pd.listSep")),
    size: pdBytes(refusal.total_bytes),
    maxSize: pdBytes(refusal.max_bytes),
  });
}

function pdPreviewHtml(preview) {
  const lines = [];
  const counts = { files: preview.file_count, size: pdBytes(preview.total_bytes) };
  if (preview.source === "git") {
    lines.push(t(preview.head_branch ? "pd.preview.gitOnBranch" : "pd.preview.git", {
      ...counts, commit: String(preview.commit).slice(0, 8), branch: preview.head_branch || "",
    }));
    if (preview.uncommitted) lines.push(t("pd.preview.uncommitted", { n: preview.uncommitted }));
  } else {
    lines.push(t("pd.preview.directory", counts));
    if (preview.inside_repo) lines.push(t("pd.preview.insideRepo", { top: preview.inside_repo }));
    lines.push(t(preview.gitignore ? "pd.preview.gitignore" : "pd.preview.noGitignore"));
    if (preview.outside_link_count) {
      lines.push(t("pd.preview.outsideLinks", {
        n: preview.outside_link_count, list: (preview.outside_links || []).join(t("pd.listSep")),
      }));
    }
    if (preview.key_file_count) {
      lines.push(t("pd.preview.keyFiles", {
        n: preview.key_file_count, list: (preview.key_files || []).join(t("pd.listSep")),
      }));
    }
  }
  const largest = (preview.largest || []).map((f) => t("pd.preview.file", { path: f.path, size: pdBytes(f.bytes) })).join(t("pd.listSep"));
  if (largest) lines.push(t("pd.preview.largest", { list: largest }));
  if (preview.limits) {
    lines.push(t("pd.preview.limits", { files: preview.limits.max_files, size: pdBytes(preview.limits.max_bytes) }));
  }
  return lines.map((line) => `<div>${esc(line)}</div>`).join("");
}

function closeProjectCardModal() {
  document.getElementById("project-dir-modal")?.remove();
}

async function openProjectCardModal(prefill = null) {
  // prefill (B129): { nodeId, path, projectId } to preview a node directory again for a project still without code.
  if (!appState.live.connected) {
    showToast(t("pd.disconnectedWarn"), "warn");
    return;
  }
  const [defaults] = await Promise.all([
    apiFetch("/api/live/projects/defaults", { cache: "no-store" }).catch(() => null),
    refreshLiveSnapshot({ silent: true }).catch(() => null),
  ]);
  const limits = defaults?.guardrails;
  closeProjectCardModal();
  const projects = appState.live.projects || [];
  const options = projects
    .map((p) => {
      const state = p.integration_commit ? t("pd.optCodeSha", { sha: String(p.integration_commit).slice(0, 8) }) : t("pd.optAwaitingImport");
      return `<option value="${esc(p.project_id)}">${esc(p.project_id)} — ${esc(p.name || "")}（${esc(state)}）</option>`;
    })
    .join("");
  const wrap = document.createElement("div");
  wrap.id = "project-dir-modal";
  wrap.className = "modal-backdrop";
  wrap.innerHTML = `
    <div class="modal-card" style="max-width:640px">
      <div class="modal-header">
        <div>
          <h2 class="modal-title">${esc(t("pd.modalTitle"))}</h2>
          <p class="modal-sub">${esc(t("pd.modalSub"))}</p>
        </div>
        <button id="btn-close-project-dir" class="btn-icon">✕</button>
      </div>
      <div style="padding:14px 18px;overflow-y:auto;display:flex;flex-direction:column;gap:10px">
        <div class="form-group">
          <label class="form-label">${esc(t("pd.modeLabel"))}</label>
          <select id="pd-mode" class="select">
            ${projects.length ? `<option value="bind">${esc(t("pd.modeBind"))}</option>` : ""}
            <option value="path">${esc(t("pd.modePath"))}</option>
            <option value="push">${esc(t("pd.modePush"))}</option>
            <option value="node">${esc(t("pd.modeNode"))}</option>
            <option value="url">${esc(t("pd.modeUrl"))}</option>
          </select>
        </div>
        <div id="pd-node-group" style="display:none;flex-direction:column;gap:10px">
          <div class="form-group"><label class="form-label">${esc(t("pd.nodeLabel"))}</label>
            <select id="pd-node" class="select"></select></div>
          <div class="form-group"><label class="form-label">${esc(t("pd.nodePathLabel"))}</label>
            <input id="pd-node-path" class="input" placeholder="C:\\Users\\me\\my-app" /></div>
          <div id="pd-node-status" class="muted" style="font-size:12px"></div>
          <div id="pd-preview" class="pd-preview hidden"></div>
        </div>
        <div id="pd-bind" class="form-group">
          <label class="form-label">${esc(t("pd.registeredProjectLabel"))}</label>
          <select id="pd-project" class="select">${options}</select>
        </div>
        <div id="pd-create" style="display:flex;flex-direction:column;gap:10px">
          <div style="display:flex;gap:10px">
            <div class="form-group" style="flex:1"><label class="form-label">${esc(t("pd.projectIdLabel"))}</label><input id="pd-id" class="input" placeholder="my-app" /></div>
            <div class="form-group" style="flex:1"><label class="form-label">${esc(t("inspCard.cmdName"))}</label><input id="pd-name" class="input" placeholder="${esc(t("pd.nameOptionalPlaceholder"))}" /></div>
          </div>
          <div class="form-group" id="pd-path-group"><label class="form-label">${esc(t("pd.localPathLabel"))}</label><input id="pd-path" class="input" placeholder="/home/me/my-app" /></div>
          <div id="pd-url-group" style="display:none;flex-direction:column;gap:10px">
            <div id="pd-github" class="pd-github hidden"></div>
            <div class="form-group"><label class="form-label" for="pd-url">${esc(t("pd.urlLabel"))}</label><input id="pd-url" class="input" spellcheck="false" placeholder="https://github.com/owner/repo.git" /></div>
            <div class="form-group"><label class="form-label" for="pd-token">${esc(t("pd.tokenLabel"))}</label>
              <input id="pd-token" class="input" type="password" autocomplete="off" spellcheck="false" placeholder="${esc(t("pd.tokenPlaceholder"))}" />
              <div id="pd-token-state" class="muted" style="font-size:11.5px;margin-top:4px"></div></div>
            <div id="pd-url-status" class="muted" style="font-size:12px" role="status"></div>
          </div>
          <div style="display:flex;gap:10px">
            <div class="form-group" style="flex:1" id="pd-branch-group"><label class="form-label" id="pd-branch-label">${esc(t("pd.importBranchLabel"))}</label><input id="pd-branch" class="input" value="main" /></div>
            <div class="form-group" style="flex:1"><label class="form-label">${esc(t("pd.maxAttemptsLabel"))}</label><input id="pd-attempts" class="input" type="number" min="1" placeholder="${esc(limits?.max_total_attempts_per_run ?? t("pd.defaultUnavailable"))}" /></div>
            <div class="form-group" style="flex:1"><label class="form-label">${esc(t("pd.maxRetriesLabel"))}</label><input id="pd-retries" class="input" type="number" min="0" placeholder="${esc(limits?.max_retries_per_task ?? t("pd.defaultUnavailable"))}" /></div>
          </div>
        </div>
        <div id="pd-push-box" class="hidden" style="display:flex;flex-direction:column;gap:8px">
          <div class="form-label">${esc(t("pd.pushCmdLabel"))}</div>
          <textarea id="pd-push-cmd" class="textarea" readonly style="min-height:64px;font-family:var(--font-mono, monospace);font-size:11.5px"></textarea>
          <div class="muted" style="font-size:11.5px">${esc(t("pd.pushHint"))}</div>
        </div>
        <div id="pd-error" class="muted" style="color:var(--danger-ink);font-size:12px;overflow-wrap:anywhere"></div>
      </div>
      <div class="modal-footer"><div id="pd-nested-hint" class="pd-nested-hint hidden" role="alert"></div><div class="modal-footer-btns">
        <button id="pd-cancel" class="btn btn-secondary">${esc(t("modal.cancel"))}</button>
        <button id="pd-submit" class="btn btn-primary">${esc(t("pd.confirmBtn"))}</button>
      </div></div>
    </div>`;
  document.body.appendChild(wrap);

  const $ = (id) => document.getElementById(id);
  let pendingPush = null; // project id waiting for "完成导入"
  let nodePreview = null; // F60: { node_id, path, preview } the operator is looking at
  let hostTokens = []; // F67: which hosts have a token stored (never the tokens), read once when the dialog opens
  let integrationItems = []; // F67: /api/live/integrations, read when the dialog opens and when the Integrations window closes
  let integrationsSeen = null; // what the last read said, to tell a change from a mere look
  let branchMode = ""; // the mode the branch field was last set up for
  // What git would use for a host, in the Broker's order: the stored token, else the login of a switched-on
  // integration that speaks for the host (connected or not, so the line can say which).
  const credentialFor = (host) => {
    const stored = hostTokens.find((entry) => entry.host === host);
    if (stored) return stored;
    const item = integrationItems.find((entry) => entry.enabled !== false && (entry.git_hosts || []).includes(host));
    if (!item) return null;
    const login = { integration: item.id, state: item.status?.state, account: item.status?.account };
    return login.state === "connected" ? { host, set: true, source: "integration", set_at: item.status.since, login } : { host, set: false, login };
  };
  const syncTokenState = () => {
    const host = upstreamHostOf($("pd-url").value);
    $("pd-token").disabled = Boolean($("pd-url").value.trim()) && !host;
    $("pd-token-state").textContent = $("pd-url").value.trim()
      ? upstreamTokenStateText(host, credentialFor(host)) : t("pd.tokenHint");
  };
  const setError = (msg) => ($("pd-error").textContent = msg || "");
  const syncMode = () => {
    const mode = $("pd-mode").value;
    $("pd-bind").style.display = mode === "bind" ? "" : "none";
    $("pd-create").style.display = mode === "bind" ? "none" : "flex";
    $("pd-path-group").style.display = mode === "path" ? "" : "none";
    $("pd-node-group").style.display = mode === "node" ? "flex" : "none";
    $("pd-url-group").style.display = mode === "url" ? "flex" : "none";
    // From a git address the branch is optional: left empty, the repository's default branch is used.
    if ((mode === "url") !== (branchMode === "url")) {
      $("pd-branch").value = mode === "url" ? "" : "main";
      $("pd-branch").placeholder = mode === "url" ? t("pd.urlBranchPlaceholder") : "";
      $("pd-branch-label").textContent = t(mode === "url" ? "pd.urlBranchLabel" : "pd.importBranchLabel");
    }
    branchMode = mode;
    syncTokenState();
    // A node import takes the directory's current commit; the branch only names a staging ref, so it is not asked.
    $("pd-branch-group").style.display = mode === "node" ? "none" : "";
    renderNestedHint(mode === "node" ? nodePreview : null);
    $("pd-submit").textContent = mode === "bind" ? t("pd.submitBind") : mode === "path" ? t("pd.submitPath")
      : mode === "url" ? t(pendingPush ? "pd.submitUrlRetry" : "pd.submitUrl")
      : mode === "node" ? t(nodePreview ? "pd.submitNodeImport" : "pd.submitPreview") : t("pd.submitPush");
    setError("");
  };
  // B129: independent repositories inside the directory are not imported; say so next to the confirm button and
  // offer to import one of them instead.
  const renderNestedHint = (shown) => {
    const hint = $("pd-nested-hint");
    const nested = pdNestedHint(shown);
    hint.classList.toggle("hidden", !nested);
    hint.innerHTML = nested ? `<div>${esc(nested.text)}</div>
      <div class="pd-nested-actions">${nested.dirs.map((dir) => `<button type="button" class="btn btn-secondary btn-xs" data-pd-subdir="${esc(dir.path)}">${esc(t("pd.importSubdirInstead", { dir: dir.rel }))}</button>`).join("")}</div>` : "";
    hint.querySelectorAll("[data-pd-subdir]").forEach((btn) => btn.addEventListener("click", () => {
      $("pd-node-path").value = btn.dataset.pdSubdir;
      dropPreview();
      $("pd-submit").click(); // preview the subdirectory right away
    }));
  };
  const dropPreview = () => {
    nodePreview = null;
    $("pd-preview").classList.add("hidden");
    $("pd-preview").innerHTML = "";
    syncMode();
  };
  $("pd-mode").addEventListener("change", syncMode);
  $("pd-node").addEventListener("change", dropPreview);
  $("pd-node-path").addEventListener("input", dropPreview);
  // F67: choose a repository from the connected GitHub login instead of typing its address. Picking one fills the
  // address and the branch, and proposes the project's ID and name while those are still empty.
  const picker = typeof createGithubRepoPicker === "function" ? createGithubRepoPicker($("pd-github"), {
    onPick: (repo) => {
      const fields = githubPickedFields(repo, { id: $("pd-id").value.trim(), name: $("pd-name").value.trim() }, (appState.live.projects || []).map((p) => p.project_id));
      $("pd-url").value = fields.url;
      $("pd-branch").value = fields.branch;
      $("pd-id").value = fields.id;
      $("pd-name").value = fields.name;
      syncTokenState();
      setError("");
    },
    onStale: () => loadIntegrations(),
  }) : null;
  const loadIntegrations = () => apiFetch("/api/live/integrations", { cache: "no-store" }).then((data) => {
    if (document.getElementById("project-dir-modal") !== wrap) return;
    integrationItems = data.integrations || [];
    // A refusal that said "connect" (or "connect again") describes what held before: once a login was connected,
    // disconnected or switched off, it is not shown as if it still held.
    const seen = JSON.stringify(integrationItems.map((item) => [item.id, item.enabled, item.status?.state, item.status?.account]));
    if (integrationsSeen !== null && seen !== integrationsSeen) setError("");
    integrationsSeen = seen;
    if (!pendingPush) picker?.setItem(integrationItems.find((item) => (item.capabilities || []).includes("repositories")));
    syncTokenState();
  }).catch(() => {});
  const onIntegrationsClosed = () => {
    if (document.getElementById("project-dir-modal") === wrap) loadIntegrations();
    else document.removeEventListener("bswat:integrations-closed", onIntegrationsClosed);
  };
  document.addEventListener("bswat:integrations-closed", onIntegrationsClosed);
  loadIntegrations();
  $("pd-url").addEventListener("input", () => {
    picker?.addressChanged($("pd-url").value.trim());
    syncTokenState();
  });
  apiFetch("/api/live/git-credentials", { cache: "no-store" }).then((data) => {
    hostTokens = data.hosts || [];
    if (document.getElementById("project-dir-modal") === wrap) syncTokenState();
  }).catch(() => {});
  if (prefill) {
    $("pd-mode").value = "node";
    $("pd-node-path").value = prefill.path || "";
    $("pd-id").value = prefill.projectId || "";
  }
  syncMode();
  pdFillNodes($("pd-node"), prefill?.nodeId);
  $("btn-close-project-dir").addEventListener("click", closeProjectCardModal);
  $("pd-cancel").addEventListener("click", closeProjectCardModal);

  const finish = async (projectId, sourcePath = "") => {
    await refreshLiveSnapshot({ silent: true });
    const project = (appState.live.projects || []).find((p) => p.project_id === projectId);
    closeProjectCardModal();
    if (project) placeProjectCard(project, sourcePath);
  };

  $("pd-submit").addEventListener("click", async () => {
    const mode = $("pd-mode").value;
    const btn = $("pd-submit");
    setError("");
    btn.disabled = true;
    try {
      if (mode === "node") {
        const nodeId = $("pd-node").value;
        const path = $("pd-node-path").value.trim();
        if (!nodeId) throw new Error(t("pd.noNodes"));
        if (!nodePreview) {
          const diag = await apiFetch(`/api/live/nodes/${encodeURIComponent(nodeId)}/import-preview`, {
            method: "POST",
            body: JSON.stringify({ path }),
          });
          const done = await pdWaitForOperation(diag.diag_id, (status) => {
            $("pd-node-status").textContent = t(status === "PENDING" ? "pd.nodeWaiting" : "pd.nodePreviewing");
          });
          if (!done) return; // the dialog was closed
          $("pd-node-status").textContent = "";
          if (done.status !== "PASSED") throw new Error(pdRefusalText(done.result));
          nodePreview = { node_id: nodeId, path, preview: done.result.preview };
          $("pd-preview").innerHTML = pdPreviewHtml(nodePreview.preview);
          $("pd-preview").classList.remove("hidden");
          syncMode();
          return;
        }
        const branch = pdImportBranchName(nodePreview.preview.head_branch);
        const request = { node_id: nodeId, path, commit: nodePreview.preview.commit, branch };
        // A project registered earlier that has no code yet (one made for a push import, say) takes this import.
        const typedId = $("pd-id").value.trim().toLowerCase();
        const awaiting = projects.find((p) => p.project_id === typedId && !p.integration_commit);
        let projectId = pendingPush || (awaiting ? typedId : "");
        let operation;
        if (projectId) {
          operation = (await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/import`, {
            method: "POST",
            body: JSON.stringify(request),
          })).import_operation;
        } else {
          projectId = $("pd-id").value.trim().toLowerCase();
          if (!/^[a-z0-9][a-z0-9_-]{1,31}$/.test(projectId)) throw new Error(t("pd.errInvalidProjectId"));
          const guardrails = {};
          if ($("pd-attempts").value) guardrails.max_total_attempts_per_run = Number($("pd-attempts").value);
          if ($("pd-retries").value !== "") guardrails.max_retries_per_task = Number($("pd-retries").value);
          const res = await apiFetch("/api/live/projects", {
            method: "POST",
            body: JSON.stringify({ project_id: projectId, name: $("pd-name").value.trim(), source: "node", guardrails, ...request }),
          });
          // The project exists from here on; a failed import is retried into it.
          pendingPush = projectId;
          $("pd-id").disabled = true;
          $("pd-mode").disabled = true;
          if (res.import_error) throw new Error(res.import_error);
          operation = res.import_operation;
        }
        const pushBytes = Math.max(Number(nodePreview.preview.total_bytes) || 0, Number(nodePreview.preview.history_bytes) || 0);
        const started = Date.now();
        const done = await pdWaitForOperation(operation.diag_id, (status) => {
          $("pd-node-status").textContent = status === "PENDING" ? t("pd.nodeWaiting") : t("pd.nodePushing", {
            size: pdBytes(pushBytes), minutes: Math.floor((Date.now() - started) / 60000),
          });
        });
        if (!done) {
          // Closed while the node pushes: the push goes on, and the project's card goes on the canvas now.
          await refreshLiveSnapshot({ silent: true });
          const project = (appState.live.projects || []).find((p) => p.project_id === projectId);
          if (project) placeProjectCard(project);
          return;
        }
        $("pd-node-status").textContent = "";
        if (done.status !== "PASSED") {
          dropPreview(); // what failed may have changed the directory or the preview: look again before retrying
          throw new Error(pdRefusalText(done.result));
        }
        // The card keeps no path: the directory is on another machine, and where the code came from is the
        // Broker's to say (it shows on the card); a path here would read as one on the Broker's own machine.
        await finish(projectId);
        return;
      }
      if (mode === "url") {
        // F67: the Broker asks the address, creates the project, then fetches the branch as a job it reports on.
        let projectId = pendingPush;
        if (projectId) {
          await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/import`, { method: "POST", body: JSON.stringify({ source: "url" }) });
        } else {
          projectId = $("pd-id").value.trim().toLowerCase();
          if (!/^[a-z0-9][a-z0-9_-]{1,31}$/.test(projectId)) throw new Error(t("pd.errInvalidProjectId"));
          const url = $("pd-url").value.trim();
          if (!url) throw new Error(t("upstream.err.invalid_address"));
          const token = $("pd-token").value.trim();
          if (token) {
            // Stored on the Broker's machine for this host before the address is asked; the field is then cleared.
            const saved = await apiFetch("/api/live/git-credentials", { method: "PUT", body: JSON.stringify({ url, token }) });
            $("pd-token").value = "";
            hostTokens = [...hostTokens.filter((entry) => entry.host !== saved.credential.host), saved.credential];
            syncTokenState();
          }
          $("pd-url-status").textContent = t("pd.urlAsking");
          const guardrails = {};
          if ($("pd-attempts").value) guardrails.max_total_attempts_per_run = Number($("pd-attempts").value);
          if ($("pd-retries").value !== "") guardrails.max_retries_per_task = Number($("pd-retries").value);
          await apiFetch("/api/live/projects", {
            method: "POST",
            body: JSON.stringify({ project_id: projectId, name: $("pd-name").value.trim(), source: "url", url, branch: $("pd-branch").value.trim(), guardrails }),
          });
          // The project exists from here on; a failed fetch is retried into it.
          pendingPush = projectId;
          for (const id of ["pd-id", "pd-mode", "pd-url", "pd-branch", "pd-token"]) $(id).disabled = true;
          picker?.remove();
        }
        const started = Date.now();
        const done = await upstreamWaitJob(projectId, () => {
          if ($("pd-url-status")) $("pd-url-status").textContent = t("pd.urlFetching", { minutes: Math.floor((Date.now() - started) / 60000) });
        }, () => document.getElementById("project-dir-modal") === wrap);
        if (!done) {
          // Closed while the Broker fetches: the fetch goes on, and the project's card goes on the canvas now.
          await refreshLiveSnapshot({ silent: true });
          const project = (appState.live.projects || []).find((p) => p.project_id === projectId);
          if (project) placeProjectCard(project);
          return;
        }
        $("pd-url-status").textContent = "";
        if (done.outcome !== "imported") {
          syncMode();
          throw done;
        }
        await finish(projectId);
        return;
      }
      if (mode === "bind") {
        const project = projects.find((p) => p.project_id === $("pd-project").value);
        if (!project) throw new Error(t("pd.errSelectProject"));
        closeProjectCardModal();
        placeProjectCard(project);
        return;
      }
      const branch = $("pd-branch").value.trim() || "main";
      if (pendingPush) {
        await apiFetch(`/api/live/projects/${encodeURIComponent(pendingPush)}/import`, {
          method: "POST",
          body: JSON.stringify({ branch }),
        });
        await finish(pendingPush);
        return;
      }
      const projectId = $("pd-id").value.trim().toLowerCase();
      if (!/^[a-z0-9][a-z0-9_-]{1,31}$/.test(projectId)) throw new Error(t("pd.errInvalidProjectId"));
      const guardrails = {};
      if ($("pd-attempts").value) guardrails.max_total_attempts_per_run = Number($("pd-attempts").value);
      if ($("pd-retries").value !== "") guardrails.max_retries_per_task = Number($("pd-retries").value);
      const res = await apiFetch("/api/live/projects", {
        method: "POST",
        body: JSON.stringify({
          project_id: projectId,
          name: $("pd-name").value.trim(),
          source: mode,
          path: $("pd-path").value.trim(),
          branch,
          guardrails,
        }),
      });
      if (mode === "push" || res.import_error) {
        // Wait for the push (or a retry after a failed path import): the project exists but has no code yet.
        pendingPush = projectId;
        $("pd-mode").disabled = true;
        $("pd-id").disabled = true;
        $("pd-push-cmd").value = res.push?.command || "";
        $("pd-push-box").classList.remove("hidden");
        $("pd-submit").textContent = t("pd.finishImportBtn");
        if (res.import_error) setError(t("pd.localImportFailed", { error: res.import_error }));
        return;
      }
      // B135: a plain folder was snapshotted; say what came in, and what did not.
      const snap = res.import?.snapshot;
      if (snap) {
        const skipped = (snap.nested_repo_count || 0) + (snap.outside_link_count || 0);
        showToast(t("pd.localSnapshotDone", { path: res.import.source?.path || "", files: snap.file_count, size: pdBytes(snap.total_bytes) })
          + (skipped ? `\n${t("pd.localSnapshotSkipped", { count: snap.nested_repo_count || 0, links: snap.outside_link_count || 0 })}` : ""), "success");
      }
      await finish(projectId, $("pd-path").value.trim());
    } catch (err) {
      if (document.getElementById("project-dir-modal") !== wrap) return; // closed meanwhile: nowhere to say it
      $("pd-url-status").textContent = "";
      setError(err.detail?.code === "project_id_deleted" ? t("pd.errProjectIdDeleted", { name: err.detail.name })
        : mode === "url" ? upstreamErrorText(err) : err.message || String(err));
    } finally {
      btn.disabled = false;
    }
  });
}
