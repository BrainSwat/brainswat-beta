/* Topology Studio · Project and env card inspectors; add/remove cards. Classic script sharing the global scope; load order is set in index.html. */

function postMergeCommandRow(command = {}, index = "") {
  return `<div class="post-merge-command" data-command-index="${index}">
    <label>${esc(t("inspCard.cmdName"))}<input class="input" name="name" required maxlength="64" value="${esc(command.name || "")}" /></label>
    <label>${esc(t("inspCard.cmdCommand"))}<textarea class="textarea" name="cmd" required rows="2">
${esc(command.cmd || "")}</textarea></label>
    <label>${esc(t("inspCard.cmdTimeout"))}<input class="input" name="timeout_sec" type="number" min="5" max="1800" placeholder="300"
      value="${esc(command.timeout_sec ?? "")}" /></label>
    <button type="button" class="btn btn-secondary btn-xs" data-remove-command>${esc(t("inspCard.cmdRemove"))}</button>
  </div>`;
}

function updatePostMergeFormAvailability(form) {
  const data = projectMergeChecks(form.dataset.projectId);
  const connected = appState.live.connected;
  const reason = !connected ? t("brainChat.statusDisconnected") : !data ? t("inspCard.postMergeUnknown") : "";
  form.querySelector(".post-merge-unavailable").textContent = reason;
  const fields = form.querySelector(".post-merge-fields");
  fields.disabled = Boolean(reason || form.dataset.saving);
  fields.hidden = Boolean(reason && !form.dataset.dirty);
}

function renderPostMergeForm(slot, projectId, previousForm) {
  if (previousForm?.dataset.projectId === projectId && previousForm.dataset.dirty) {
    slot.append(previousForm);
    updatePostMergeFormAvailability(previousForm);
    return;
  }
  const settings = projectMergeChecks(projectId)?.post_merge_verification;
  const commands = settings?.commands || [];
  slot.innerHTML = `
    <form id="post-merge-form" class="info-card" data-project-id="${esc(projectId)}">
      <div class="form-label">${esc(t("inspCard.postMergeTitle"))}</div>
      <div class="muted text-xs" style="margin:-2px 0 6px">${esc(t("inspCard.postMergeDesc"))}</div>
      <div class="muted text-xs post-merge-unavailable" role="status"></div>
      <fieldset class="post-merge-fields">
        <label><input type="checkbox" name="enabled" role="switch" ${settings ? "checked" : ""} /> ${esc(t("inspCard.postMergeEnable"))}</label>
        <fieldset class="post-merge-commands" ${settings ? "" : "disabled hidden"}>
          <label><input type="checkbox" name="include_task_commands" ${settings?.include_task_commands !== false ? "checked" : ""} />
            ${esc(t("inspCard.postMergeIncludeTask"))}</label>
          <div class="post-merge-command-list">${commands.map(postMergeCommandRow).join("")}</div>
          <button type="button" class="btn btn-secondary btn-xs" data-add-command>${esc(t("inspCard.addCmd"))}</button>
        </fieldset>
        <button type="submit" class="btn btn-primary btn-xs">${esc(t("inspCard.savePostMerge"))}</button>
      </fieldset>
      <div class="text-xs post-merge-error" role="alert"></div>
    </form>`;
  const form = slot.firstElementChild;
  const commandFields = form.querySelector(".post-merge-commands");
  const commandList = form.querySelector(".post-merge-command-list");
  const enabled = form.elements.namedItem("enabled");
  const error = form.querySelector(".post-merge-error");
  updatePostMergeFormAvailability(form);
  form.addEventListener("input", () => { form.dataset.dirty = "true"; });
  enabled.addEventListener("change", () => {
    commandFields.disabled = commandFields.hidden = !enabled.checked;
    const includeTaskCmds = form.elements.namedItem("include_task_commands")?.checked;
    if (enabled.checked && !includeTaskCmds && !commandList.children.length) {
      commandList.insertAdjacentHTML("beforeend", postMergeCommandRow());
    }
  });
  commandFields.addEventListener("click", (event) => {
    if (event.target.matches("[data-add-command]")) {
      commandList.insertAdjacentHTML("beforeend", postMergeCommandRow());
    } else if (event.target.matches("[data-remove-command]")) {
      event.target.closest(".post-merge-command").remove();
    } else {
      return;
    }
    form.dataset.dirty = "true";
  });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (form.dataset.saving || !projectMergeChecks(projectId)) return;
    const body = {};
    if (enabled.checked) {
      body.include_task_commands = form.elements.namedItem("include_task_commands").checked;
      body.commands = [...commandList.children].map((row) => {
        const command = { required: true, ...commands[row.dataset.commandIndex] };
        command.name = row.querySelector("[name=name]").value;
        command.cmd = row.querySelector("[name=cmd]").value;
        const timeout = row.querySelector("[name=timeout_sec]");
        if (timeout.value) command.timeout_sec = timeout.valueAsNumber;
        else delete command.timeout_sec;
        return command;
      });
      if (!body.commands.length && !body.include_task_commands) {
        error.textContent = t("inspCard.postMergeEmptyErr");
        return;
      }
    }
    form.dataset.dirty = form.dataset.saving = "true";
    error.textContent = "";
    updatePostMergeFormAvailability(form);
    try {
      await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/post-merge-verification`, {
        method: "PUT", body: JSON.stringify(body),
      });
      showToast(t("inspCard.postMergeSaved"), "success");
      await refreshLiveSnapshot({ silent: true });
      delete form.dataset.dirty;
      if (form.isConnected) renderPostMergeForm(form.parentElement, projectId);
    } catch (err) {
      error.textContent = err.message;
      showToast(t("inspCard.postMergeSaveFailed", { message: err.message }), "error");
    } finally {
      delete form.dataset.saving;
      updatePostMergeFormAvailability(form);
    }
  });
}

/** F45: the project's GitHub PR settings as the snapshot shows them (never the token reference itself), or null. */
function projectGithubPr(projectId) {
  const project = (appState.live.projects || []).find((p) => p.project_id === projectId);
  return project ? (project.config?.github_pr || { enabled: false }) : null;
}

const GITHUB_PR_TOKEN_REF = /^(?:env:[A-Za-z_][A-Za-z0-9_]*|file:\S[^\r\n]*)$/;
const GITHUB_PR_REPOSITORY = /^(?:[A-Za-z0-9-]+\/[A-Za-z0-9_.-]+)?$/;

/** F67: where the project's pull requests go and which token opens them, as the Broker says it now (never a
 *  token). Read when the project's inspector opens and after an action on its upstream; nothing polls it. */
async function refreshGithubPrView(projectId) {
  const view = { projectId, data: null };
  appState.live.githubPrView = view;
  try {
    view.data = await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/github-pr`, { cache: "no-store" });
  } catch {
    view.data = null; // the form then shows what the snapshot has, as before this was read
  }
  if (appState.live.githubPrView !== view) return;
  const form = document.getElementById("github-pr-form");
  if (form?.dataset.projectId === projectId && !form.dataset.dirty && !form.dataset.saving) {
    renderGithubPrForm(form.parentElement, projectId);
  }
}

/** Which token opens the pull request: the order the Broker uses for every git call, the settings' token file first. */
function githubPrTokenText(host, credential) {
  const login = credential?.login;
  const who = { host, name: integrationName(login?.integration), account: login?.account || "" };
  if (credential?.set) {
    if (credential.source === "integration") return t("inspCard.githubPrWithLogin", who);
    return t(credential.source === "github_pr" ? "inspCard.githubPrWithFile" : "inspCard.githubPrWithStored", who);
  }
  if (login?.state === "needs_reconnect") return t("inspCard.githubPrLoginReconnect", who);
  return t(login ? "inspCard.githubPrNoTokenLogin" : "inspCard.githubPrNoToken", who);
}

/** The line that says where pull requests go, or why there are none for this project; "" when there is nothing to add. */
function githubPrTargetText(target) {
  if (!target) return "";
  if (!target.available) {
    const key = { other_host: "inspCard.githubPrOtherHost", local_upstream: "inspCard.githubPrLocalUpstream" }[target.reason];
    return t(key || "inspCard.githubPrBadAddress", { host: target.host || "" });
  }
  return target.from_upstream ? t("inspCard.githubPrTargetUpstream", { repository: target.repository, host: target.host, base: target.base }) : "";
}

/** The form's markup for what is known: `view` is the Broker's answer (settings as they take effect, target,
 *  credential) or null while only the snapshot's settings are known. Pure, so the tests can read every state. */
function githubPrFormHtml(projectId, settings, view, reason) {
  const target = view?.target || null;
  const unavailable = Boolean(target && !target.available);
  const targetLine = githubPrTargetText(target);
  const tokenLine = target && !unavailable ? githubPrTokenText(target.host, view.credential) : "";
  const tokenPlaceholder = settings?.token_ref_configured ? "inspCard.githubPrTokenKept"
    : view?.credential?.set ? "inspCard.githubPrTokenOptional" : "inspCard.githubPrTokenPlaceholder";
  // A project created from a GitHub address has its repository in that address: no field that would do nothing.
  const repositoryField = target?.from_upstream ? "" : `<label class="form-label" style="margin-top:8px">${esc(t("inspCard.githubPrRepository"))}
          <input class="input" name="repository" value="${esc(settings?.repository || "")}" placeholder="${esc(t("inspCard.githubPrRepositoryPlaceholder"))}" /></label>`;
  return `
    <form id="github-pr-form" class="info-card" data-project-id="${esc(projectId)}">
      <div class="form-label">${esc(t("inspCard.githubPrTitle"))}</div>
      <div class="muted text-xs" style="margin:-2px 0 6px">${esc(t("inspCard.githubPrDesc"))}</div>
      <div class="muted text-xs" role="status">${esc(reason)}</div>
      ${targetLine && !reason ? `<div class="text-xs github-pr-target${unavailable ? " is-unavailable" : ""}">${esc(targetLine)}</div>` : ""}
      <fieldset class="post-merge-fields github-pr-fields" ${reason || unavailable ? "disabled hidden" : ""}>
        <label><input type="checkbox" name="enabled" role="switch" ${settings?.enabled ? "checked" : ""} /> ${esc(t("inspCard.githubPrEnable"))}</label>
        <label><input type="checkbox" name="auto" ${settings?.auto ? "checked" : ""} /> ${esc(t("inspCard.githubPrAuto"))}</label>
        ${repositoryField}
        ${tokenLine ? `<div class="muted text-xs github-pr-token-state" style="margin-top:8px">${esc(tokenLine)}</div>` : ""}
        <label class="form-label" style="margin-top:8px">${esc(t("inspCard.githubPrToken"))}
          <input class="input" name="token_ref" autocomplete="off" spellcheck="false"
            placeholder="${esc(t(tokenPlaceholder))}" /></label>
        <div class="muted text-xs">${esc(t("inspCard.githubPrTokenHint"))}</div>
        <button type="submit" class="btn btn-primary btn-xs">${esc(t("inspCard.githubPrSave"))}</button>
      </fieldset>
      <div class="text-xs post-merge-error" role="alert"></div>
    </form>`;
}

function renderGithubPrForm(slot, projectId, previousForm) {
  if (previousForm?.dataset.projectId === projectId && previousForm.dataset.dirty) {
    slot.append(previousForm);
    return;
  }
  const snapshot = projectGithubPr(projectId);
  const reason = !appState.live.connected ? t("brainChat.statusDisconnected") : !snapshot ? t("inspCard.projectNotRegistered") : "";
  // Opening the project asks the Broker once; re-renders of the same open inspector reuse the answer.
  if (!reason && appState.live.githubPrView?.projectId !== projectId) refreshGithubPrView(projectId);
  const currentView = () => (appState.live.githubPrView?.projectId === projectId ? appState.live.githubPrView.data : null);
  const view = reason ? null : currentView();
  slot.innerHTML = githubPrFormHtml(projectId, view?.github_pr || snapshot, view, reason);
  const form = slot.firstElementChild;
  const error = form.querySelector(".post-merge-error");
  form.addEventListener("input", () => { form.dataset.dirty = "true"; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (form.dataset.saving) return;
    const field = (name) => form.elements.namedItem(name);
    const body = { enabled: field("enabled").checked, auto: field("auto").checked };
    if (field("repository")) body.repository = field("repository").value.trim();
    const tokenRef = field("token_ref").value.trim();
    // The Broker's refusal is one generic line; say here what is wrong, and never send a pasted token anywhere.
    if (tokenRef && !GITHUB_PR_TOKEN_REF.test(tokenRef)) {
      error.textContent = t("inspCard.githubPrTokenInvalid");
      return;
    }
    if (body.repository !== undefined && !GITHUB_PR_REPOSITORY.test(body.repository)) {
      error.textContent = t("inspCard.githubPrRepositoryInvalid");
      return;
    }
    // Something must open the pull request: a token file named here, or what the Broker says it would use.
    const known = currentView();
    if (body.enabled && !tokenRef && !projectGithubPr(projectId)?.token_ref_configured && !known?.credential?.set) {
      error.textContent = t(known ? "inspCard.githubPrTokenMissingAny" : "inspCard.githubPrTokenMissing");
      return;
    }
    if (tokenRef) body.token_ref = tokenRef;
    form.dataset.saving = "true";
    error.textContent = "";
    try {
      const saved = await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/github-pr`, { method: "PUT", body: JSON.stringify(body) });
      appState.live.githubPrView = { projectId, data: saved };
      showToast(t("inspCard.githubPrSaved"), "success");
      await refreshLiveSnapshot({ silent: true });
      delete form.dataset.dirty;
      if (form.isConnected) renderGithubPrForm(form.parentElement, projectId);
    } catch (err) {
      error.textContent = err.message;
      showToast(t("inspCard.githubPrSaveFailed", { message: err.message }), "error");
    } finally {
      delete form.dataset.saving;
    }
  });
}

function updateCoordinationRulesAvailability(form) {
  const data = projectMergeChecks(form.dataset.projectId);
  const connected = appState.live.connected;
  const reason = !connected ? t("brainChat.statusDisconnected") : !data ? t("inspCard.coordUnknown") : "";
  form.querySelector(".coordination-unavailable").textContent = reason;
  const fields = form.querySelector(".coordination-fields");
  fields.disabled = Boolean(reason || form.dataset.saving);
  fields.hidden = Boolean(reason && !form.dataset.dirty);
}

function renderCoordinationRulesForm(slot, projectId, previousForm) {
  if (previousForm?.dataset.projectId === projectId && previousForm.dataset.dirty) {
    slot.append(previousForm);
    updateCoordinationRulesAvailability(previousForm);
    return;
  }
  const data = projectMergeChecks(projectId);
  const policy = data?.scope_overlap_policy === "reject" ? "reject" : "queue";
  const pathsText = (data?.cross_review?.paths || []).join("\n");
  const guardrails = (appState.live.projects || []).find((p) => p.project_id === projectId)?.config?.guardrails || {};
  const runHours = (guardrails.max_run_duration_sec || 28800) / 3600;
  let savedTaskTimeoutSec = guardrails.default_task_timeout_sec ?? 1200;
  let savedTaskTimeoutMinText = String(Number((savedTaskTimeoutSec / 60).toFixed(2)));
  let savedProtectedPaths = Array.isArray(guardrails.protected_paths)
    ? guardrails.protected_paths.map((p) => String(p).trim()).filter(Boolean)
    : [];
  const protectedPathsText = savedProtectedPaths.join("\n");
  slot.innerHTML = `
    <form id="coordination-rules-form" class="info-card" data-project-id="${esc(projectId)}">
      <div class="form-label">${esc(t("inspCard.coordTitle"))}</div>
      <div class="muted text-xs coordination-unavailable" role="status"></div>
      <fieldset class="post-merge-fields coordination-fields">
        <label>${esc(t("inspCard.coordOverlapLabel"))}
          <select class="select" name="scope_overlap_policy">
            <option value="queue" ${policy === "queue" ? "selected" : ""}>${esc(t("inspCard.coordOverlapQueue"))}</option>
            <option value="reject" ${policy === "reject" ? "selected" : ""}>${esc(t("inspCard.coordOverlapReject"))}</option>
          </select>
        </label>
        <label>${esc(t("inspCard.coordCrossReviewLabel"))}
          <textarea class="textarea" name="cross_review_paths" rows="3" placeholder="src/ma_broker/**">${esc(pathsText)}</textarea>
        </label>
        <div class="muted text-xs" style="margin:-2px 0 6px">${esc(t("inspCard.coordCrossReviewHint"))}</div>
        <label>${esc(t("inspCard.runHoursLabel"))}
          <input class="input" type="number" name="max_run_hours" min="0.5" max="48" step="0.5" value="${esc(runHours)}" />
        </label>
        <div class="muted text-xs" style="margin:-2px 0 6px">${esc(t("inspCard.runHoursHint"))}</div>
        <label>${esc(t("inspCard.taskTimeoutLabel"))}
          <input class="input" type="number" name="default_task_timeout_min" min="1" max="120" step="any" value="${esc(savedTaskTimeoutMinText)}" />
        </label>
        <div class="muted text-xs" style="margin:-2px 0 6px">${esc(t("inspCard.taskTimeoutHint"))}</div>
        <label>${esc(t("inspCard.protectedPathsLabel"))}
          <textarea class="textarea" name="protected_paths" rows="3" placeholder="docs/**">${esc(protectedPathsText)}</textarea>
        </label>
        <div class="muted text-xs" style="margin:-2px 0 6px">${esc(t("inspCard.protectedPathsHint"))}</div>
        <button type="submit" class="btn btn-primary btn-xs">${esc(t("inspCard.saveCoord"))}</button>
      </fieldset>
      <div class="text-xs post-merge-error coordination-error" role="alert"></div>
    </form>`;
  const form = slot.firstElementChild;
  const error = form.querySelector(".coordination-error");
  updateCoordinationRulesAvailability(form);
  form.addEventListener("input", () => { form.dataset.dirty = "true"; });
  form.addEventListener("change", () => { form.dataset.dirty = "true"; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (form.dataset.saving || !projectMergeChecks(projectId)) return;
    const selectedPolicy = form.elements.namedItem("scope_overlap_policy").value === "reject" ? "reject" : "queue";
    const paths = form.elements.namedItem("cross_review_paths").value
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
    const timeoutRaw = form.elements.namedItem("default_task_timeout_min")?.value;
    const timeoutTrimmed = timeoutRaw === undefined ? undefined : String(timeoutRaw).trim();
    let nextTaskTimeoutSec = null;
    if (timeoutTrimmed !== undefined && timeoutTrimmed !== savedTaskTimeoutMinText) {
      const minutes = Number(timeoutTrimmed);
      if (!timeoutTrimmed || !Number.isFinite(minutes) || minutes < 1 || minutes > 120) {
        error.textContent = t("inspCard.taskTimeoutRangeErr");
        return;
      }
      const rounded = Math.round(minutes * 60);
      if (rounded !== savedTaskTimeoutSec) nextTaskTimeoutSec = rounded;
    }
    const protectedRaw = form.elements.namedItem("protected_paths")?.value;
    const nextProtectedPaths = protectedRaw === undefined
      ? null
      : String(protectedRaw)
          .split(/\r?\n/)
          .map((line) => line.trim())
          .filter(Boolean);
    const protectedChanged =
      nextProtectedPaths !== null &&
      (nextProtectedPaths.length !== savedProtectedPaths.length ||
        nextProtectedPaths.some((p, i) => p !== savedProtectedPaths[i]));
    form.dataset.dirty = form.dataset.saving = "true";
    error.textContent = "";
    updateCoordinationRulesAvailability(form);
    try {
      await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/scope-overlap-policy`, {
        method: "PUT",
        body: JSON.stringify({ policy: selectedPolicy }),
      });
      await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/cross-review`, {
        method: "PUT",
        body: JSON.stringify({ paths }),
      });
      const hours = Number(form.elements.namedItem("max_run_hours")?.value);
      if (hours && hours !== runHours) {
        await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/run-duration-limit`, {
          method: "PUT",
          body: JSON.stringify({ seconds: Math.round(hours * 3600) }),
        });
      }
      if (nextTaskTimeoutSec !== null) {
        await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/default-task-timeout`, {
          method: "PUT",
          body: JSON.stringify({ seconds: nextTaskTimeoutSec }),
        });
        savedTaskTimeoutSec = nextTaskTimeoutSec;
        savedTaskTimeoutMinText = timeoutTrimmed;
      }
      if (protectedChanged) {
        await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/protected-paths`, {
          method: "PUT",
          body: JSON.stringify({ paths: nextProtectedPaths }),
        });
        savedProtectedPaths = nextProtectedPaths;
      }
      showToast(t("inspCard.coordSaved"), "success");
      await refreshLiveSnapshot({ silent: true });
      delete form.dataset.dirty;
      if (form.isConnected) renderCoordinationRulesForm(form.parentElement, projectId);
    } catch (err) {
      error.textContent = err.message;
      showToast(t("inspCard.coordSaveFailed", { message: err.message }), "error");
    } finally {
      delete form.dataset.saving;
      updateCoordinationRulesAvailability(form);
    }
  });
}

function updateProjectVerificationFormAvailability(form) {
  const project = (appState.live.projects || []).find((p) => p.project_id === form.dataset.projectId);
  const connected = appState.live.connected;
  const reason = !connected ? t("brainChat.statusDisconnected") : !project ? t("inspCard.projectNotRegistered") : "";
  form.querySelector(".default-verify-unavailable").textContent = reason;
  const fields = form.querySelector(".default-verify-fields");
  fields.disabled = Boolean(reason || form.dataset.saving);
  fields.hidden = Boolean(reason && !form.dataset.dirty);
}

function closingCheckNodeSelectHtml(savedNodeId, workerNodes = appState.live.workerNodes || []) {
  const saved = String(savedNodeId || "").trim();
  const options = [
    `<option value="" ${!saved ? "selected" : ""}>${esc(t("inspCard.closingCheckNodeAuto"))}</option>`,
  ];
  const seen = new Set();
  for (const node of Array.isArray(workerNodes) ? workerNodes : []) {
    const id = String(node?.node_id || "").trim();
    if (!id || seen.has(id)) continue;
    const status = String(node.node_status || "").toUpperCase();
    if (status === "RETIRED" && id !== saved) continue;
    seen.add(id);
    const label = status === "ONLINE"
      ? id
      : status === "RETIRED"
        ? t("inspCard.closingCheckNodeRetired", { node: id })
        : t("inspCard.closingCheckNodeOffline", { node: id });
    options.push(`<option value="${esc(id)}" ${id === saved ? "selected" : ""}>${esc(label)}</option>`);
  }
  if (saved && !seen.has(saved)) {
    options.push(
      `<option value="${esc(saved)}" selected>${esc(t("inspCard.closingCheckNodeMissing", { node: saved }))}</option>`,
    );
  }
  return `
    <div class="closing-check-node-field">
      <label class="form-label" for="inp-closing-check-node">${esc(t("inspCard.closingCheckNodeLabel"))}</label>
      <select id="inp-closing-check-node" class="select" name="closing_check_node_id">${options.join("")}</select>
      <div class="muted text-xs">${esc(t("inspCard.closingCheckNodeHint"))}</div>
    </div>`;
}

function renderProjectVerificationForm(slot, projectId, previousForm, { landing = false, prepare = false } = {}) {
  // F59 `prepare`: the project's environment prepare commands share this editor and its save flow.
  const endpoint = prepare ? "prepare-commands" : landing ? "land-verification" : "default-verification";
  const key = prepare ? "prepare" : landing ? "landVerify" : "defaultVerify";
  const rowOptions = { required: true, defaultTimeout: prepare ? 600 : 300 };
  if (previousForm?.dataset.projectId === projectId && previousForm.dataset.dirty) {
    slot.append(previousForm);
    updateProjectVerificationFormAvailability(previousForm);
    return;
  }
  const liveConfig = (appState.live.projects || []).find((p) => p.project_id === projectId)?.config || {};
  const commands = prepare
    ? liveConfig.prepare_commands || []
    : landing
      ? liveConfig.land_verification_commands || []
      : getLiveProjectDefaultVerificationCommands(projectId);
  const savedNodeId = landing ? String(liveConfig.closing_check_node_id || "").trim() : "";
  slot.innerHTML = `
    <form id="${endpoint}-form" class="info-card" data-project-id="${esc(projectId)}">
      <div class="form-label">${esc(t(`inspCard.${key}Title`))}</div>
      <div class="muted text-xs" style="margin:-2px 0 6px">${esc(t(`inspCard.${key}Desc`))}</div>
      <div class="muted text-xs default-verify-unavailable" role="status"></div>
      <fieldset class="post-merge-fields default-verify-fields">
        <div class="post-merge-command-list" data-verify-cmd-list>${commands.map((cmd, idx) => verificationCommandRowHtml(cmd, idx, rowOptions)).join("")}</div>
        ${landing ? closingCheckNodeSelectHtml(savedNodeId) : ""}
        <div class="action-row" style="margin-top:8px">
          <button type="button" class="btn btn-secondary btn-xs" data-add-command>${esc(t("inspCard.addCmd"))}</button>
          <button type="submit" class="btn btn-primary btn-xs">${esc(t(`inspCard.${key}Save`))}</button>
        </div>
      </fieldset>
      <div class="text-xs post-merge-error default-verify-error" role="alert"></div>
    </form>`;
  const form = slot.firstElementChild;
  const commandList = form.querySelector("[data-verify-cmd-list]");
  const error = form.querySelector(".default-verify-error");
  const nodeSelect = landing ? form.querySelector('[name="closing_check_node_id"]') : null;
  if (nodeSelect) {
    nodeSelect.value = savedNodeId;
    nodeSelect.addEventListener("change", () => { form.dataset.dirty = "true"; });
  }
  updateProjectVerificationFormAvailability(form);
  bindVerificationCommandList(form, rowOptions);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const project = (appState.live.projects || []).find((p) => p.project_id === projectId);
    if (form.dataset.saving || !project) return;
    const { commands: builtCommands, error: validationErr } = collectVerificationCommands(commandList, commands);
    if (validationErr) {
      error.textContent = validationErr;
      return;
    }
    const nextNodeId = nodeSelect ? String(nodeSelect.value || "").trim() : savedNodeId;
    const nodeChanged = landing && nextNodeId !== savedNodeId;
    const sameCommand = (a, b) =>
      a?.name === b?.name &&
      a?.cmd === b?.cmd &&
      Boolean(a?.required ?? true) === Boolean(b?.required ?? true) &&
      Boolean(a?.shell) === Boolean(b?.shell) &&
      (a?.cwd_relative || ".") === (b?.cwd_relative || ".") &&
      (a?.timeout_sec ?? null) === (b?.timeout_sec ?? null);
    const commandsChanged =
      !landing || builtCommands.length !== commands.length || builtCommands.some((c, i) => !sameCommand(c, commands[i]));
    form.dataset.dirty = form.dataset.saving = "true";
    error.textContent = "";
    updateProjectVerificationFormAvailability(form);
    try {
      if (commandsChanged || !nodeChanged) {
        await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/${endpoint}`, {
          method: "PUT",
          body: JSON.stringify({ commands: builtCommands }),
        });
      }
      if (nodeChanged) {
        await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/closing-check-node`, {
          method: "PUT",
          body: JSON.stringify({ node_id: nextNodeId }),
        });
      }
      showToast(t(`inspCard.${key}Saved`), "success");
      await refreshLiveSnapshot({ silent: true });
      delete form.dataset.dirty;
      if (form.isConnected) renderProjectVerificationForm(form.parentElement, projectId, null, { landing, prepare });
    } catch (err) {
      error.textContent = err.message;
      showToast(t(`inspCard.${key}SaveFailed`, { message: err.message }), "error");
    } finally {
      delete form.dataset.saving;
      updateProjectVerificationFormAvailability(form);
    }
  });
}

function projectHasLandVerification(projectId) {
  if (!projectId) return false;
  const defaultCmds =
    typeof getLiveProjectDefaultVerificationCommands === "function"
      ? getLiveProjectDefaultVerificationCommands(projectId)
      : [];
  if (defaultCmds.length > 0) return true;
  const liveProject = (appState.live.projects || []).find((p) => p.project_id === projectId);
  const landCommands = liveProject?.config?.land_verification_commands;
  if (Array.isArray(landCommands) && landCommands.length > 0) return true;
  const configPostMerge = liveProject?.config?.post_merge_verification?.commands;
  if (Array.isArray(configPostMerge) && configPostMerge.length > 0) return true;
  const mergeCheckPostMerge =
    typeof projectMergeChecks === "function"
      ? projectMergeChecks(projectId)?.post_merge_verification?.commands
      : null;
  return Array.isArray(mergeCheckPostMerge) && mergeCheckPostMerge.length > 0;
}

/**
 * Land the integration branch to `branch` (F41) and wait for the job: shared by the project card and the chat run
 * center. `onStep(text)` gets each step as it runs. Resolves to { landed, res, lines } with the result's lines.
 */
async function landProjectMain(projectId, branch, onStep = () => {}) {
  const url = `/api/live/projects/${encodeURIComponent(projectId)}/integration/land-main`;
  const stepText = {
    start: t("inspCard.landStep.start"),
    fetch: t("inspCard.landStep.fetch"),
    merge: t("inspCard.landStep.merge"),
    verify: t("inspCard.landStep.verify"),
    fast_forward: t("inspCard.landStep.fast_forward", { branch }),
    push: t("inspCard.landStep.push"),
    sync: t("inspCard.landStep.sync"),
  };
  let job = await apiFetch(url, { method: "POST" });
  while (job && job.status === "running") {
    onStep(stepText[job.step] || job.step);
    await new Promise((resolve) => setTimeout(resolve, 1500));
    job = (await apiFetch(url)).job;
  }
  const res = job?.result || {};
  const lines = [res.message || t("inspCard.landNoResult")];
  if (res.conflicts?.length) lines.push(t("inspCard.landConflicts", { files: res.conflicts.join(", ") }));
  for (const f of res.failed || []) {
    lines.push(t("inspCard.landFailedCmd", { name: f.name, code: f.exit_code, cmd: f.cmd }), f.output_tail || "");
  }
  if (res.push) lines.push(res.push.pushed ? t("inspCard.landPushed") : res.push.skipped || t("inspCard.landPushFailed", { error: res.push.error }));
  if (res.sync) lines.push(res.sync.ok ? t("inspCard.landSynced", { branch }) : t("inspCard.landSyncFailed", { error: res.sync.error }));
  if (res.redeploy_hint) lines.push(res.redeploy_hint);
  return { landed: res.outcome === "landed" || res.outcome === "up_to_date", res, lines: lines.filter(Boolean) };
}

/** The verification line of the project's first screen: the first default command, or that none is set. */
function projectVerifyRowHtml(commands, project) {
  const first = commands[0]?.cmd || "";
  if (first) {
    const more = commands.length > 1 ? ` <span class="muted">+${commands.length - 1}</span>` : "";
    return `<span class="inspector-row-value" title="${esc(first)}"><code>${esc(first)}</code>${more}</span>`;
  }
  const other = typeof projectHasVerification === "function" && projectHasVerification(project);
  return `<span class="inspector-row-value${other ? "" : " is-warn"}">${esc(t(other ? "inspCard.row.verifyOther" : "cards.noVerification"))}</span>`;
}

function renderProjectInspector(titleEl, bodyEl, entity, placed, canvas) {
  const previousForm = bodyEl.querySelector("#post-merge-form");
  const previousCoordinationForm = bodyEl.querySelector("#coordination-rules-form");
  const previousGithubPrForm = bodyEl.querySelector("#github-pr-form");
  const previousDefaultVerifyForm = bodyEl.querySelector("#default-verification-form");
  const previousLandVerifyForm = bodyEl.querySelector("#land-verification-form");
  const previousPrepareForm = bodyEl.querySelector("#prepare-commands-form");
  const previousTimerRules = bodyEl.querySelector("#timer-rules");
  const previousMemory = bodyEl.querySelector("#memory-block");
  const liveProject = (appState.live.projects || []).find((p) => p.project_id === entity.project_id);
  const branch = String(liveProject?.config?.git?.protected_branches?.[0] || "main").replace(/^refs\/heads\//, "");
  const canIntegrationOps = Boolean(appState.live.connected && liveProject);
  const integrationFb = entity.project_id ? appState.live.integrationFeedback.get(entity.project_id) : null;
  const aheadRaw = liveProject?.commits_ahead_of_main ?? liveProject?.ahead_of_main ?? null;
  const aheadLine =
    typeof aheadRaw === "number" && Number.isFinite(aheadRaw)
      ? t("inspCard.aheadOfMain", { count: aheadRaw })
      : "";
  const defaultVerifyCmds =
    entity.project_id && typeof getLiveProjectDefaultVerificationCommands === "function"
      ? getLiveProjectDefaultVerificationCommands(entity.project_id)
      : [];
  const quickVerifyVal = defaultVerifyCmds[0]?.cmd || "";
  // F60: code imported from a directory on another node; the three actions below work on the Broker's machine only.
  const nodeSource = liveProject?.node_source || null;
  // F67: created from a git address. The Broker syncs from and pushes to that address itself; "take back" and
  // "land" need a source directory on the Broker's machine, which this project does not have.
  const upstream = !nodeSource && typeof upstreamBlockHtml === "function" ? liveProject?.config?.upstream || null : null;
  const projectSource = projectSourceText(entity);
  const governing = placed ? projectGoverningOn(entity.project_id, canvas.id) : null;
  const governingLine = governingLineText(governing);
  // B135: a project imported from plain files on the Broker's machine has no branches: no sync, no export.
  const plainFiles = liveProject?.source?.kind === "local_dir" && !liveProject.source.is_git;
  // B136: "Pull to Local" (the integration branch into agent/integration of the source repository) stays, in Settings.
  const localGit = liveProject?.source?.kind === "local_dir" && liveProject.source.is_git;
  const deliverPlan = entity.project_id && canIntegrationOps ? deliveryPlans.get(deliveryKey(entity.project_id, null))?.plan || null : null;
  // A redraw of the inspector already open on this project (live updates redraw it) reuses what was read on opening;
  // opening it reads again and shows nothing older meanwhile.
  const reopened = bodyEl.querySelector?.("#project-sync")?.dataset?.projectId !== entity.project_id;
  const syncPlan = entity.project_id && canIntegrationOps && !reopened ? syncPlans.get(entity.project_id)?.plan || null : null;

  titleEl.textContent = t("inspCard.projectTitle", { name: entity.name });
  bodyEl.innerHTML = `
    <div class="inspector-summary">
      <div class="inspector-summary-head">
        <div class="inspector-summary-name">${esc(entity.name)}</div>
        ${projectSource ? `<div class="inspector-summary-meta" id="project-source" title="${esc(projectSource)}">${esc(projectSource)}</div>` : ""}
        ${aheadLine ? `<div class="inspector-summary-meta">${esc(aheadLine)}</div>` : ""}
        ${governingLine ? `<div class="inspector-summary-meta${governing.status === "governing" ? "" : " is-warn"}" id="project-governing">${esc(governing.status === "governing" ? governingLine : governingNoticeText(governing))}</div>` : ""}
        ${governing && governing.status !== "governing" ? `<div class="inspector-summary-actions">${governingSwitchButtonHtml(entity.project_id, canvas.id)}</div>` : ""}
      </div>
      ${entity.project_id ? projectCodeStateHtml(entity.project_id) : ""}

      ${nodeSource ? `<div class="muted text-xs inspector-source-note" id="project-node-source" role="status">${esc(t("inspCard.nodeSourceNote", { node: nodeSource.node_id, path: nodeSource.path }))}</div>` : ""}
      ${upstream ? upstreamBlockHtml(entity.project_id) : ""}
      ${plainFiles ? `<div class="muted text-xs inspector-source-note" id="project-plain-files" role="status">${esc(t("inspCard.plainFilesNote", { path: liveProject.source.path }))}</div>` : ""}
      <!-- B136: the project's two directions, decided by the Broker from its recorded source. -->
      <div class="inspector-summary-actions sync-actions" id="project-sync-actions">
        <span class="sync-slot" id="project-deliver">${entity.project_id ? deliverButtonHtml(deliverPlan, { attrs: 'id="btn-deliver"', size: "btn-sm", tipId: "project-deliver-tip", readOnly: !canIntegrationOps, ahead: syncPlan?.ahead ?? null }) : ""}</span>
        <span class="sync-slot" id="project-sync">${entity.project_id ? syncButtonHtml(syncPlan, { attrs: 'id="btn-sync"', tipId: "project-sync-tip", readOnly: !canIntegrationOps }) : ""}</span>
      </div>
      <div id="project-sync-conflict-slot"></div>
      <div id="project-land-verify-hint" class="land-verify-hint text-xs ${deliverPlan?.reason_code === "no_verification" ? "" : "hidden"}" role="status">
        <span>${esc(t("inspCard.landMainNeedVerifyHint", { branch }))}</span>
        <button type="button" id="btn-land-fill-verify" class="land-verify-hint-link">${esc(t("inspCard.landMainGoFillBtn"))}</button>
      </div>
      <div id="project-integration-feedback" data-project-id="${esc(entity.project_id || "")}" class="text-xs integration-feedback ${integrationFb ? (integrationFb.ok ? "is-ok" : "is-error") : "hidden"}" role="${integrationFb && !integrationFb.ok ? "alert" : "status"}">${integrationFb ? esc(integrationFb.text) : ""}</div>
    </div>

    <div class="inspector-quick">
      <div class="inspector-rows">
        ${liveProject ? `<button type="button" class="inspector-row" id="btn-row-verify">
          <span class="inspector-row-label">${esc(t("inspCard.row.verify"))}</span>
          ${projectVerifyRowHtml(defaultVerifyCmds, liveProject)}
        </button>
        <button type="button" class="inspector-row" id="btn-row-timer">
          <span class="inspector-row-label">${esc(t("inspCard.row.timer"))}</span>
          <span class="inspector-row-value" id="project-timer-row">${typeof timerRowText === "function" ? esc(timerRowText(entity.project_id)) : ""}</span>
        </button>
        <button type="button" class="inspector-row" id="btn-row-memory">
          <span class="inspector-row-label">${esc(t("inspCard.row.memory"))}</span>
          <span class="inspector-row-value" id="project-memory-row">${typeof memoryRowText === "function" ? esc(memoryRowText(entity.project_id)) : ""}</span>
        </button>` : ""}
        <div class="inspector-row is-field" title="${esc(t("inspCard.taskLanguageHint"))}">
          <label class="inspector-row-label" for="inp-dir-task-lang">${esc(t("inspCard.taskLanguageLabel"))}</label>
          <select id="inp-dir-task-lang" class="select">
            ${[["", "inspCard.taskLanguageUnset"], ["zh-CN", "inspCard.taskLanguageZh"], ["en", "inspCard.taskLanguageEn"]]
              .map(([value, key]) => `<option value="${value}" ${(entity.task_language || "") === value ? "selected" : ""}>${esc(t(key))}</option>`).join("")}
          </select>
        </div>
      </div>
      ${promptSummaryHtml(entity, placed)}
    </div>

    <details id="project-settings" class="inspector-advanced">
      <summary class="inspector-advanced-summary">${esc(t("inspCard.settings"))}</summary>
      <div class="inspector-advanced-body">
        <div class="form-group">
          <label class="form-label" for="inp-project-quick-verify">${esc(t("inspCard.quickVerifyLabel"))}</label>
          <div class="inspector-quick-verify-row">
            <input id="inp-project-quick-verify" class="input" value="${esc(quickVerifyVal)}" placeholder="${esc(t("inspCard.quickVerifyPlaceholder"))}" ${canIntegrationOps ? "" : "disabled"} />
            <button type="button" id="btn-project-quick-verify-save" class="btn btn-secondary btn-sm" ${canIntegrationOps ? "" : "disabled"}>${esc(t("inspCard.save"))}</button>
          </div>
          ${defaultVerifyCmds.length > 1 ? `<div class="muted text-xs" style="margin-top:4px">${esc(t("inspCard.quickVerifyMoreHint", { count: defaultVerifyCmds.length }))}</div>` : ""}
        </div>
        <div id="land-verification-settings"></div>
        ${localGit ? `<div class="form-group" id="project-export-local">
          <div class="muted text-xs" style="margin-bottom:4px">${esc(t("inspCard.exportIntegrationHint", { path: liveProject.source.path }))}</div>
          <button type="button" id="btn-export-integration" class="btn btn-secondary btn-sm" ${canIntegrationOps ? "" : "disabled"}>${esc(t("inspCard.exportIntegrationBtn"))}</button>
        </div>` : ""}
        ${upstream ? upstreamTokenHtml(entity.project_id, canIntegrationOps) : ""}
        ${upstream ? upstreamPushHtml(entity.project_id, canIntegrationOps && Boolean(liveProject.integration_commit)) : ""}
        ${liveProject ? '<div id="timer-rules-settings"></div><div id="memory-settings"></div>' : ""}
      </div>
    </details>

    <details id="inspector-advanced-config" class="inspector-advanced">
      <summary class="inspector-advanced-summary">${esc(t("insp.advancedConfig"))}</summary>
      <div class="inspector-advanced-body">
        <div class="form-group"><label class="form-label" for="inp-dir-name">${esc(t("inspCard.projectNameLabel"))}</label><input id="inp-dir-name" class="input" value="${esc(entity.name)}" /></div>
        ${projectStatusHtml(entity)}
        ${placed ? `<div class="inspector-summary-actions"><button type="button" id="btn-rebind-project" class="btn btn-secondary btn-xs" title="${esc(t("canvasSetup.rebindSub"))}">${esc(t("canvasSetup.rebindBtn"))}</button></div>` : ""}
        <div id="prepare-commands-settings"></div>
        <div id="default-verification-settings"></div>
        <div id="post-merge-settings"></div>
        <div id="coordination-rules-settings"></div>
        <div id="github-pr-settings"></div>
        <div class="form-group">
          <label class="form-label" for="inp-dir-path">${esc(t("inspCard.sourceDirLabel"))}</label>
          <div style="display:flex;gap:6px;align-items:center">
            <input id="inp-dir-path" class="input" value="${esc(nodeSource ? nodeSource.path : entity.path)}" style="flex:1"${nodeSource ? ` readonly title="${esc(t("inspCard.nodeSourceNote", { node: nodeSource.node_id, path: nodeSource.path }))}"` : ""} />
            ${!nodeSource
              ? `<button id="btn-open-dir-explorer" type="button" class="btn btn-primary btn-xs" style="flex-shrink:0" title="${esc(t("inspCard.openDirTitle"))}">${esc(t("inspCard.openDirBtn"))}</button>`
              : ""}
          </div>
        </div>
        <div class="form-row">
          <div class="form-group"><label class="form-label" for="inp-dir-branch">${esc(t("inspCard.integrationBranchLabel"))}</label><input id="inp-dir-branch" class="input" value="${esc(entity.integration_branch || "agent/integration")}" /></div>
          <div class="form-group"><label class="form-label" for="inp-dir-wt">${esc(t("inspCard.isolationLabel"))}</label>
            <select id="inp-dir-wt" class="select">
              <option value="true" ${entity.worktree_mode ? "selected" : ""}>${esc(t("inspCard.isolationWorktree"))}</option>
              <option value="false" ${!entity.worktree_mode ? "selected" : ""}>${esc(t("inspCard.isolationDirect"))}</option>
            </select>
          </div>
        </div>
        <div class="form-group"><label class="form-label" for="inp-dir-hint">${esc(t("inspCard.projectSummaryHintLabel"))}</label><input id="inp-dir-hint" class="input" value="${esc(entity.summary_hint || "")}" /></div>
        <div class="action-row">
          <button id="btn-remove-canvas" type="button" class="btn btn-secondary btn-sm">${esc(t("inspAgent.removeFromCanvasBtn"))}</button>
          <button id="btn-delete-inv" type="button" class="btn btn-danger btn-sm">${esc(t("inspAgent.deleteGloballyBtn"))}</button>
        </div>
      </div>
    </details>
  `;
  const quickVerifyInput = document.getElementById("inp-project-quick-verify");
  const quickVerifySaveBtn = document.getElementById("btn-project-quick-verify-save");
  quickVerifySaveBtn?.addEventListener("click", async () => {
    const pid = entity.project_id;
    if (!pid || !quickVerifyInput) return;
    const cmdText = quickVerifyInput.value.trim();
    const nextCommands = cmdText
      ? [
          {
            name: defaultVerifyCmds[0]?.name || "default",
            cmd: cmdText,
            required: true,
            ...(defaultVerifyCmds[0]?.timeout_sec ? { timeout_sec: defaultVerifyCmds[0].timeout_sec } : {}),
          },
          ...defaultVerifyCmds.slice(1),
        ]
      : defaultVerifyCmds.slice(1);
    quickVerifySaveBtn.disabled = true;
    try {
      await apiFetch(`/api/live/projects/${encodeURIComponent(pid)}/default-verification`, {
        method: "PUT",
        body: JSON.stringify({ commands: nextCommands }),
      });
      showToast(t("inspCard.quickVerifySaved"), "success");
      await refreshLiveSnapshot({ silent: true });
      renderInspector();
    } catch (err) {
      showToast(t("inspCard.quickVerifySaveFailed", { message: err.message }), "error");
    } finally {
      if (quickVerifySaveBtn.isConnected) quickVerifySaveBtn.disabled = false;
    }
  });
  renderProjectVerificationForm(
    document.getElementById("default-verification-settings"),
    entity.project_id || "",
    previousDefaultVerifyForm
  );
  renderProjectVerificationForm(
    document.getElementById("land-verification-settings"),
    entity.project_id || "",
    previousLandVerifyForm,
    { landing: true }
  );
  renderProjectVerificationForm(
    document.getElementById("prepare-commands-settings"),
    entity.project_id || "",
    previousPrepareForm,
    { prepare: true }
  );
  renderPostMergeForm(document.getElementById("post-merge-settings"), entity.project_id || "", previousForm);
  renderCoordinationRulesForm(
    document.getElementById("coordination-rules-settings"),
    entity.project_id || "",
    previousCoordinationForm
  );
  renderGithubPrForm(document.getElementById("github-pr-settings"), entity.project_id || "", previousGithubPrForm);
  // F49: timer rules, with the project's other settings (one interface, no separate automation page).
  if (typeof renderTimerRules === "function") {
    renderTimerRules(document.getElementById("timer-rules-settings"), entity.project_id || "", previousTimerRules);
  }
  // F76: memory, with the project's other settings: the preferences are the same in every project's block.
  if (typeof renderMemory === "function") {
    renderMemory(document.getElementById("memory-settings"), entity.project_id || "", previousMemory);
  }
  bindPromptSummary(entity);
  document.getElementById("btn-row-verify")?.addEventListener("click", () => focusQuickVerifyInput());
  document.getElementById("btn-row-memory")?.addEventListener("click", () => {
    const settings = document.getElementById("project-settings");
    if (settings) settings.open = true;
    document.getElementById("memory-settings")?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  });
  document.getElementById("btn-row-timer")?.addEventListener("click", () => {
    const settings = document.getElementById("project-settings");
    if (settings) settings.open = true;
    document.getElementById("timer-rules-settings")?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  });
  const focusQuickVerifyInput = () => {
    const settings = document.getElementById("project-settings");
    if (settings) settings.open = true;
    const inp = document.getElementById("inp-project-quick-verify");
    if (inp) {
      inp.scrollIntoView?.({ behavior: "smooth", block: "center" });
      inp.focus?.();
    }
  };
  document.getElementById("btn-land-fill-verify")?.addEventListener("click", focusQuickVerifyInput);
  const setIntegrationFeedback = (ok, text) => {
    if (entity.project_id) appState.live.integrationFeedback.set(entity.project_id, { ok, text });
    // Look the element up each time: a landing job outlives re-renders of the inspector.
    const fbEl = document.getElementById("project-integration-feedback");
    if (!fbEl || fbEl.dataset.projectId !== (entity.project_id || "")) return;
    fbEl.textContent = text;
    fbEl.classList.remove("hidden", "is-ok", "is-error");
    fbEl.classList.add(ok ? "is-ok" : "is-error");
    fbEl.setAttribute("role", ok ? "status" : "alert");
  };
  const clearIntegrationFeedback = () => {
    if (entity.project_id) appState.live.integrationFeedback.delete(entity.project_id);
    const fbEl = document.getElementById("project-integration-feedback");
    if (!fbEl || fbEl.dataset.projectId !== (entity.project_id || "")) return;
    fbEl.textContent = "";
    fbEl.classList.add("hidden");
  };
  if (upstream) bindUpstreamBlock(entity, setIntegrationFeedback);
  // B135/B136: Deliver ↑ and Sync ↓. Their sentences and counts are read when the inspector opens and after each
  // action, never on a timer. Deliver's count is the sync plan's `ahead`: integration commits the destination lacks.
  const ownsSlot = (id) => {
    const box = document.getElementById(id);
    return box && box.dataset.projectId === entity.project_id ? box : null; // null: another project is open now
  };
  const busyLabel = (btn, text) => {
    const label = btn.querySelector?.(".sync-label");
    if (label) label.textContent = text;
    else btn.textContent = text;
  };
  const currentSync = () => syncPlans.get(entity.project_id)?.plan || null;
  // A redraw that would draw the same button keeps the element (and its listener) instead of replacing it.
  const setSlot = (box, html) => {
    if (box.drawnHtml === html && box.firstElementChild) return;
    box.innerHTML = html;
    box.drawnHtml = html;
  };
  const redrawDeliver = (plan) => {
    const box = ownsSlot("project-deliver");
    if (!box) return;
    const ahead = currentSync()?.ahead ?? null;
    setSlot(box, deliverButtonHtml(plan, { attrs: 'id="btn-deliver"', size: "btn-sm", tipId: "project-deliver-tip", readOnly: !canIntegrationOps, ahead }));
    document.getElementById("project-land-verify-hint")?.classList.toggle("hidden", plan?.reason_code !== "no_verification");
    if (plan && !deliverIsPrLink(plan, ahead)) bind("btn-deliver", onDeliver);
  };
  const redrawSync = (plan) => {
    const box = ownsSlot("project-sync");
    if (!box) return;
    setSlot(box, syncButtonHtml(plan, { attrs: 'id="btn-sync"', tipId: "project-sync-tip", readOnly: !canIntegrationOps }));
    bind("btn-sync", onSync);
    redrawDeliver(deliveryPlans.get(deliveryKey(entity.project_id, null))?.plan || null);
    redrawConflict(plan);
  };
  const redrawConflict = async (plan) => {
    const slot = document.getElementById("project-sync-conflict-slot");
    if (!slot) return;
    const open = plan?.open_sync;
    const entry = syncPlans.get(entity.project_id);
    let agents = entry?.plan === plan ? entry.agents : undefined; // read once per plan read
    if (agents === undefined && open?.status === "CONFLICT" && (!open.task || ["CANCELLED", "DROPPED", "FAILED_EXHAUSTED"].includes(open.task.status)) && defaultVerifyCmds.length) {
      try {
        agents = (await apiFetch(`/api/live/projects/${encodeURIComponent(entity.project_id)}/sync-agents`, { cache: "no-store" })).agents || [];
      } catch {
        agents = [];
      }
      if (entry?.plan === plan) entry.agents = agents;
    }
    if (!ownsSlot("project-sync")) return;
    slot.innerHTML = syncConflictHtml(entity.project_id, plan, agents || [], { canDispatch: canIntegrationOps, hasVerify: defaultVerifyCmds.length > 0, readOnly: !canIntegrationOps });
    bind("btn-sync-conflict-task", onConflictTask);
  };
  const bind = (id, handler) => {
    const button = document.getElementById(id);
    if (!button || button.dataset.bound) return; // bound already: a redraw that kept the button
    button.dataset.bound = "1";
    button.addEventListener("click", handler);
  };
  const reloadBoth = (pid) => {
    if (!canIntegrationOps) return;
    loadSyncPlan(pid, redrawSync);
    loadDeliveryPlan(pid, null, redrawDeliver);
  };
  const onDeliver = async (event) => {
    const btn = event.currentTarget;
    const pid = entity.project_id;
    if (!pid) return;
    btn.disabled = true;
    busyLabel(btn, t("deliver.busy"));
    try {
      await saveNow();
      const done = await runDelivery(pid, null, (step) => setIntegrationFeedback(true, step));
      if (done) {
        setIntegrationFeedback(done.ok, done.message);
        showToast(done.message, done.ok ? "success" : "error");
        refreshLiveSnapshot({ silent: true }).catch(() => {});
      }
    } catch (err) {
      setIntegrationFeedback(false, err.message);
      showToast(t("deliver.failed", { message: err.message }), "error");
    } finally {
      if (btn.isConnected) {
        btn.disabled = false;
        busyLabel(btn, t("deliver.btn"));
      }
      reloadBoth(pid);
    }
  };
  const onSync = async (event) => {
    const btn = event.currentTarget;
    const pid = entity.project_id;
    if (!pid) return;
    btn.disabled = true;
    busyLabel(btn, t("sync.busy"));
    try {
      await saveNow();
      const done = await runSync(pid, (step) => setIntegrationFeedback(true, step));
      if (done?.conflict) {
        // The conflict panel (files and the task offer) says it; a toast and a line here would repeat it.
        clearIntegrationFeedback();
        refreshLiveSnapshot({ silent: true }).catch(() => {});
      } else if (done) {
        setIntegrationFeedback(done.ok, done.message);
        showToast(done.message, done.ok ? "success" : "error");
        refreshLiveSnapshot({ silent: true }).catch(() => {});
      }
    } catch (err) {
      setIntegrationFeedback(false, err.message);
      showToast(t("sync.failed", { message: err.message }), "error");
    } finally {
      if (btn.isConnected) {
        btn.disabled = false;
        busyLabel(btn, t("sync.btn"));
      }
      reloadBoth(pid);
    }
  };
  const onConflictTask = async (event) => {
    const btn = event.currentTarget;
    const pid = entity.project_id;
    const plan = currentSync();
    const open = plan?.open_sync;
    const agent = document.getElementById("sel-sync-conflict-agent")?.value || "";
    const runSel = document.getElementById("sel-sync-conflict-run");
    const runId = runSel?.value || "";
    if (!pid || !open || !agent) return;
    const runTitle = runId ? runSel.options?.[runSel.selectedIndex]?.textContent || runId : t("sync.conflict.newRun", { label: open.label, integration: plan.integration_branch });
    if (!confirm(syncConflictConfirmText(open, agent, plan.integration_branch, runTitle, plan))) return;
    btn.disabled = true;
    try {
      const res = await apiFetch(`/api/live/projects/${encodeURIComponent(pid)}/sync/conflict-task`, {
        method: "POST",
        body: JSON.stringify({ sync_id: btn.dataset.syncId || open.sync_id, target_agent: agent, ...(runId ? { run_id: runId } : {}), canvas_id: canvas?.id }),
      });
      const message = t("sync.conflict.done", { task: res.task_id, agent, run: res.run_id });
      setIntegrationFeedback(true, message);
      showToast(message, "success");
      refreshLiveSnapshot({ silent: true }).catch(() => {});
    } catch (err) {
      setIntegrationFeedback(false, err.message);
      showToast(t("sync.failed", { message: err.message }), "error");
    } finally {
      if (btn.isConnected) btn.disabled = false;
      reloadBoth(pid);
    }
  };
  if (entity.project_id && canIntegrationOps) {
    syncPlanRedraw = { projectId: entity.project_id, redraw: redrawSync };
    document.getElementById("project-deliver").dataset.projectId = entity.project_id;
    document.getElementById("project-sync").dataset.projectId = entity.project_id;
    if (deliverPlan && !deliverIsPrLink(deliverPlan, syncPlan?.ahead ?? null)) bind("btn-deliver", onDeliver);
    if (syncPlan) {
      bind("btn-sync", onSync);
      redrawConflict(syncPlan);
    }
    // Read on opening the project (and after an action), never on a timer: the sync plan may ask the upstream.
    if (!syncPlan && !(syncPlans.get(entity.project_id)?.loading && !reopened)) loadSyncPlan(entity.project_id, redrawSync);
    deliveryPlanFor(entity.project_id, null, redrawDeliver, 5000);
  }
  document.getElementById("btn-export-integration")?.addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    const pid = entity.project_id;
    if (!pid) return;
    btn.disabled = true;
    btn.textContent = t("inspCard.exporting");
    try {
      await saveNow();
      const res = await apiFetch(`/api/live/projects/${encodeURIComponent(pid)}/integration/export`, { method: "POST" });
      const oldShort = res.old_commit ? String(res.old_commit).slice(0, 8) : t("inspCard.noneNewBranch");
      const newShort = res.new_commit ? String(res.new_commit).slice(0, 8) : "-";
      const branchName = res.branch || "agent/integration";
      const msg = res.old_commit && res.old_commit === res.new_commit
        ? t("inspCard.exportedUpToDate", { branch: branchName, oldSha: oldShort, newSha: newShort })
        : t("inspCard.exportedUpdated", { branch: branchName, oldSha: oldShort, newSha: newShort });
      setIntegrationFeedback(true, msg);
      showToast(msg, "success");
    } catch (err) {
      setIntegrationFeedback(false, err.message);
      showToast(t("inspCard.exportFailed", { message: err.message }), "error");
    } finally {
      if (btn.isConnected) {
        btn.disabled = false;
        btn.textContent = t("inspCard.exportIntegrationBtn");
      }
    }
  });
  bindTextInput("inp-dir-name", (v) => (entity.name = v), { redraw: true });
  // A project imported from a node keeps its source there: the field only shows it (B131 ③).
  if (!nodeSource) bindTextInput("inp-dir-path", (v) => (entity.path = v), { redraw: true });
  bindTextInput("inp-dir-branch", (v) => (entity.integration_branch = v));
  bindTextInput("inp-dir-hint", (v) => (entity.summary_hint = v), { redraw: true });
  document.getElementById("btn-open-dir-explorer")?.addEventListener("click", async () => {
    try {
      await saveNow();
      const res = await apiFetch(`/api/directories/${encodeURIComponent(entity.id)}/open-explorer`, {
        method: "POST",
        body: JSON.stringify({ path: entity.path }),
      });
      if (!res.ok && res.exists === false) {
        if (confirm(t("inspCard.dirMissingConfirm", { path: res.resolved_path }))) {
          const res2 = await apiFetch(`/api/directories/${encodeURIComponent(entity.id)}/open-explorer`, {
            method: "POST",
            body: JSON.stringify({ path: entity.path, create_if_missing: true }),
          });
          showToast(res2.detail || t("inspCard.dirCreatedOpened", { path: res2.opened_path }), "success");
        }
        return;
      }
      showToast(res.detail || t("inspCard.dirOpened", { path: res.opened_path }), res.desktop_warning ? "warn" : "success");
    } catch (err) {
      showToast(t("inspCard.dirOpenFailed", { message: err.message }), "error");
    }
  });
  document.getElementById("inp-dir-wt").addEventListener("change", (e) => {
    entity.worktree_mode = e.target.value === "true";
    scheduleSave();
    renderCanvas();
  });
  document.getElementById("inp-dir-task-lang").addEventListener("change", (e) => {
    // F56: compiled into every connected Agent's instructions, so the sync banner shows the pending write.
    entity.task_language = e.target.value;
    scheduleSave();
  });
  document.getElementById("btn-remove-canvas").addEventListener("click", () => removeCardFromCanvas(entity.id, canvas));
  document.getElementById("btn-delete-inv").addEventListener("click", () => deleteEntityGlobally(entity.id, "projects"));
  document.getElementById("btn-rebind-project")?.addEventListener("click", () => openRebindProjectModal(entity, canvas));
  bodyEl.querySelector("[data-governing-switch]")?.addEventListener("click", (event) => {
    const btn = event.currentTarget;
    switchGoverningCanvas(btn.dataset.governingSwitch, btn.dataset.canvasId, btn);
  });
  bindProjectCodeStateActions();
  const archiveProjBtn = document.getElementById("btn-archive-project");
  if (archiveProjBtn) {
    archiveProjBtn.addEventListener("click", () => {
      archiveLiveProject(archiveProjBtn.dataset.projectId, archiveProjBtn.dataset.archived === "true");
    });
  }
  const deleteProjBtn = document.getElementById("btn-delete-project");
  deleteProjBtn?.addEventListener("click", () => openDeleteProjectModal(deleteProjBtn.dataset.projectDelete));
}

function renderEnvInspector(titleEl, bodyEl, entity, placed, canvas) {
  titleEl.textContent = t("inspCard.envTitle", { name: entity.name });
  const envSt = entity.status?.state || "";
  const envBadge =
    envSt === "IDLE"
      ? `<span class="pill" style="color:var(--ok-ink);border-color:var(--ok-line);background:var(--ok-bg)">${esc(t("inspCard.envBadgeOnline"))}${entity.status?.latency_ms !== undefined ? ` (${entity.status.latency_ms}ms)` : ""}</span>`
      : envSt === "FAULT"
      ? `<span class="pill" style="color:var(--danger-ink);border-color:var(--danger-line);background:var(--danger-bg)">${esc(t("inspCard.envBadgeUnreachable"))}</span>`
      : `<span class="pill">${esc(t("inspCard.envBadgeUnprobed"))}</span>`;

  const knownWorkerNodes = Array.from(
    new Set([
      ...(appState.live.workers || []).map((w) => w.node_id).filter(Boolean),
      ...(appState.nodeHub.nodes || []).map((n) => n.node_id).filter(Boolean),
      ...(entity.worker_node_id && entity.worker_node_id !== "broker-local" ? [entity.worker_node_id] : []),
    ])
  );
  const boundWorkerNode = (entity.worker_node_id || "").trim();

  const envMeta = [
    entity.env_type || "",
    entity.host ? `${entity.host}${entity.port ? ":" + entity.port : ""}` : "",
  ].filter(Boolean).join(" · ");

  bodyEl.innerHTML = `
    <div class="inspector-summary">
      <div class="inspector-summary-head">
        <div class="inspector-summary-name">${esc(entity.name)}</div>
        ${envMeta ? `<div class="inspector-summary-meta">${esc(envMeta)}</div>` : ""}
      </div>
      <div>${envBadge}</div>
      <div class="inspector-summary-actions">
        <button id="btn-open-env-terminal" type="button" class="btn btn-primary btn-sm">${esc(t("inspCard.openTerminalBtn"))}</button>
        <button id="btn-probe-env" type="button" class="btn btn-secondary btn-sm">${esc(boundWorkerNode ? t("inspCard.probeFromNode", { node: boundWorkerNode }) : t("inspCard.manualProbe"))}</button>
      </div>
    </div>

    <div class="inspector-quick">
        <div class="form-group"><label class="form-label" for="inp-env-workdir">${esc(t("inspCard.envWorkDirLabel"))}</label><input id="inp-env-workdir" class="input" value="${esc(entity.work_dir || "")}" placeholder="${esc(t("inspCard.envWorkDirPlaceholder"))}" />
          <div class="text-xs ${entity.work_dir ? "hidden" : "is-warn-text"}" id="env-workdir-empty">${esc(t("inspCard.envWorkDirEmpty"))}</div></div>
        <div class="form-group"><label class="checkbox-label"><input id="inp-env-exclusive" type="checkbox" ${entity.exclusive_only ? "checked" : ""} /> ${esc(t("inspCard.envExclusiveLabel"))}</label><div class="muted text-xs">${esc(t("inspCard.envExclusiveHint"))}</div></div>
        ${promptSummaryHtml(entity, placed)}
    </div>

    <details id="inspector-advanced-config" class="inspector-advanced">
      <summary class="inspector-advanced-summary">${esc(t("insp.advancedConfig"))}</summary>
      <div class="inspector-advanced-body">
        <div class="info-card" style="border-left:3px solid ${envSt === "IDLE" ? "var(--ok)" : envSt === "FAULT" ? "var(--danger)" : "var(--offline)"}">
          <div class="form-group" style="margin-bottom:7px">
            <label class="form-label" for="inp-env-worker-node">${t("inspCard.envDialerLabel")}</label>
            <select id="inp-env-worker-node" class="select">
              <option value="" ${!boundWorkerNode ? "selected" : ""}>${esc(t("inspCard.envBrokerLocalOpt"))}</option>
              ${knownWorkerNodes
                .map(
                  (nid) =>
                    `<option value="${esc(nid)}" ${boundWorkerNode === nid ? "selected" : ""}>${esc(t("inspCard.envNodeOpt", { id: nid }))}</option>`
                )
                .join("")}
            </select>
          </div>
          <div class="text-xs muted" style="line-height:1.5;margin-bottom:8px">
            ${esc(entity.status?.detail || t("inspCard.envProbeHint"))}
            ${entity.status?.last_probed_at ? `<div style="margin-top:2px;opacity:0.75">${esc(t("inspCard.envLastProbed", { time: entity.status.last_probed_at }))}</div>` : ""}
          </div>
          ${
            boundWorkerNode
              ? `<div class="action-row"><button id="btn-sync-env-mcp" type="button" class="btn btn-secondary btn-xs" title="${esc(t("inspCard.syncEnvMcpTitle"))}">${esc(t("inspCard.syncEnvMcpBtn"))}</button></div>`
              : ""
          }
        </div>
        <div class="form-group"><label class="form-label" for="inp-env-name">${esc(t("inspCard.envNameLabel"))}</label><input id="inp-env-name" class="input" value="${esc(entity.name)}" /></div>
        <div class="form-row">
          <div class="form-group"><label class="form-label" for="inp-env-type">${esc(t("inspCard.envTypeLabel"))}</label>
            <select id="inp-env-type" class="select">${ENV_TYPES.map((et) => `<option value="${et}" ${entity.env_type === et ? "selected" : ""}>${et}</option>`).join("")}</select>
          </div>
          <div class="form-group"><label class="form-label" for="inp-env-os">${esc(t("inspCard.envOsLabel"))}</label>
            <select id="inp-env-os" class="select">${["windows", "macos", "linux", "unknown"].map((o) => `<option value="${o}" ${entity.os === o ? "selected" : ""}>${o}</option>`).join("")}</select>
          </div>
        </div>
        <div class="form-row">
          <div class="form-group"><label class="form-label" for="inp-env-host">${esc(t("inspCard.envHostLabel"))}</label><input id="inp-env-host" class="input" value="${esc(entity.host || "")}" placeholder="${esc(t("inspCard.envHostPlaceholder"))}" /></div>
          <div class="form-group"><label class="form-label" for="inp-env-port">${esc(t("inspCard.envPortLabel"))}</label><input id="inp-env-port" class="input" type="number" value="${entity.port ?? ""}" placeholder="${esc(t("inspCard.envPortPlaceholder"))}" /></div>
        </div>
        <div class="form-group"><label class="form-label" for="inp-env-cred">${esc(t("inspCard.envCredLabel"))}</label><input id="inp-env-cred" class="input" value="${esc(entity.credential_ref || "")}" placeholder="${esc(t("inspCard.envCredPlaceholder"))}" /></div>
        <div class="form-row">
          <div class="form-group"><label class="form-label" for="inp-env-max-files">${esc(t("inspCard.envMaxFilesLabel"))}</label><input id="inp-env-max-files" class="input" type="number" min="1" value="${entity.transfer_max_files ?? ""}" placeholder="20000" /></div>
          <div class="form-group"><label class="form-label" for="inp-env-max-mb">${esc(t("inspCard.envMaxMbLabel"))}</label><input id="inp-env-max-mb" class="input" type="number" min="1" value="${entity.transfer_max_mb ?? ""}" placeholder="512" /></div>
        </div>
        <div class="form-group"><label class="form-label" for="inp-env-hint">${esc(t("inspCard.envHintLabel"))}</label><input id="inp-env-hint" class="input" value="${esc(entity.summary_hint || "")}" /></div>
        <div class="action-row">
          ${
            placed._virtual
              ? `<button id="btn-place-env-project" type="button" class="btn btn-secondary btn-sm">${esc(t("inspCard.placeEnvOnCanvas"))}</button>`
              : `<button id="btn-remove-canvas" type="button" class="btn btn-secondary btn-sm">${esc(t("inspAgent.removeFromCanvasBtn"))}</button>`
          }
          <button id="btn-delete-inv" type="button" class="btn btn-danger btn-sm">${esc(t("inspAgent.deleteGloballyBtn"))}</button>
        </div>
      </div>
    </details>
  `;
  const publishEnvPolicyQuiet = async () => {
    try {
      await saveNow();
      await apiFetch("/api/policy/publish", {
        method: "POST",
        body: JSON.stringify({ canvas_id: getActiveCanvas().id }),
      });
    } catch {
      // ignore if offline
    }
  };
  document.getElementById("inp-env-worker-node")?.addEventListener("change", async (e) => {
    entity.worker_node_id = e.target.value;
    scheduleSave();
    renderCanvas();
    renderInspector();
    await publishEnvPolicyQuiet();
    if (entity.worker_node_id) {
      showToast(t("inspCard.envBoundToast", { name: entity.name, node: entity.worker_node_id }), "success");
    }
  });
  document.getElementById("btn-sync-env-mcp")?.addEventListener("click", async () => {
    try {
      await publishEnvPolicyQuiet();
      await apiFetch(`/api/live/nodes/${encodeURIComponent(boundWorkerNode)}/diagnostics`, {
        method: "POST",
        body: JSON.stringify({ kind: "provision_env_mcp" }),
      });
      showToast(t("inspCard.envMcpTriggeredToast", { node: boundWorkerNode }), "success");
    } catch (err) {
      showToast(t("inspCard.envMcpFailedToast", { message: err.message }), "error");
    }
  });
  document.getElementById("btn-probe-env").addEventListener("click", async () => {
    const btn = document.getElementById("btn-probe-env");
    if (btn) {
      btn.disabled = true;
      btn.textContent = t("inspCard.envProbing");
    }
    try {
      await saveNow();
      const res = await apiFetch(`/api/envs/${encodeURIComponent(entity.id)}/probe`, {
        method: "POST",
        body: JSON.stringify({ worker_node_id: entity.worker_node_id || "" }),
      });
      entity.status = {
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
        t("inspCard.envProbeResultToast", {
          status: res.probe.ok ? t("cards.envOnline") : t("cards.envUnreachable"),
          ms: res.probe.latency_ms,
          detail: res.probe.detail,
        }),
        res.probe.ok && res.probe.ssh_auth_ok !== false ? "success" : "warn"
      );
    } catch (err) {
      showToast(t("inspAgent.probeFailedToast", { message: err.message }), "error");
      if (btn) {
        btn.disabled = false;
        btn.textContent = t("inspCard.manualProbeWithIcon");
      }
    }
  });
  document.getElementById("btn-open-env-terminal").addEventListener("click", async () => {
    try {
      await saveNow();
      const res = await apiFetch(`/api/envs/${encodeURIComponent(entity.id)}/open-terminal`, {
        method: "POST",
        body: JSON.stringify({
          env_type: entity.env_type,
          host: entity.host,
          port: entity.port,
          credential_ref: entity.credential_ref,
        }),
      });
      showToast(res.detail || t("inspCard.terminalStartedToast", { cmd: res.command }), res.desktop_warning ? "warn" : "success");
    } catch (err) {
      showToast(t("inspCard.terminalFailedToast", { message: err.message }), "error");
    }
  });
  bindTextInput("inp-env-name", (v) => (entity.name = v), { redraw: true });
  bindTextInput("inp-env-host", (v) => (entity.host = v), { redraw: true });
  bindTextInput("inp-env-port", (v) => (entity.port = v ? Number(v) : null));
  bindTextInput("inp-env-cred", (v) => (entity.credential_ref = v));
  bindTextInput("inp-env-workdir", (v) => {
    entity.work_dir = v.trim();
    document.getElementById("env-workdir-empty")?.classList.toggle("hidden", Boolean(entity.work_dir));
  });
  const positiveOrNull = (v) => (Number(v) >= 1 ? Math.floor(Number(v)) : null);
  bindTextInput("inp-env-max-files", (v) => (entity.transfer_max_files = positiveOrNull(v)));
  bindTextInput("inp-env-max-mb", (v) => (entity.transfer_max_mb = positiveOrNull(v)));
  bindTextInput("inp-env-hint", (v) => (entity.summary_hint = v), { redraw: true });
  bindPromptSummary(entity);
  document.getElementById("inp-env-type").addEventListener("change", (e) => {
    entity.env_type = e.target.value;
    scheduleSave();
    renderCanvas();
  });
  document.getElementById("inp-env-exclusive").addEventListener("change", (e) => {
    entity.exclusive_only = e.target.checked;
    scheduleSave();
  });
  document.getElementById("inp-env-os").addEventListener("change", (e) => {
    entity.os = e.target.value;
    scheduleSave();
    renderCanvas();
  });
  document.getElementById("btn-remove-canvas")?.addEventListener("click", () => removeCardFromCanvas(entity.id, canvas));
  document.getElementById("btn-place-env-project")?.addEventListener("click", () => {
    placeCardOnCanvas(canvas, entity.id, "env");
    scheduleSave();
    renderAll({ forceInspector: true });
    showToast(t("inspCard.envPlacedToast", { name: entity.name, canvas: canvas.name }), "success");
  });
  document.getElementById("btn-delete-inv").addEventListener("click", () => deleteEntityGlobally(entity.id, "envs"));
}


function removeCardFromCanvas(entityId, canvas) {
  canvas.cards = canvas.cards.filter((card) => card.entity_id !== entityId);
  canvas.edges = canvas.edges.filter((e) => e.source !== entityId && e.target !== entityId);
  appState.selection = null;
  scheduleSave();
  renderAll();
}

function deleteEntityGlobally(entityId, bucket) {
  appState.data.inventory[bucket] = appState.data.inventory[bucket].filter((n) => n.id !== entityId);
  for (const c of appState.data.canvases) {
    c.cards = c.cards.filter((card) => card.entity_id !== entityId);
    c.edges = c.edges.filter((e) => e.source !== entityId && e.target !== entityId);
  }
  appState.selection = null;
  scheduleSave();
  renderAll();
  showToast(t("inspCard.deletedGloballyToast", { id: entityId }), "warn");
}

function addNewCard(kind, opts = {}) {
  const suffix = Math.random().toString(36).slice(2, 6);
  const canvas = getActiveCanvas();
  const workerNodeId = String(opts.workerNodeId || "").trim();
  const envType = String(opts.envType || "local").trim();
  const placeOnProject = opts.placeOnProject !== undefined ? Boolean(opts.placeOnProject) : appState.viewLayer !== "infra";
  let entity;
  if (kind === "agent") {
    const id = `agent-${suffix}`;
    entity = {
      id,
      kind: "agent",
      name: t("inspCard.newAgentName", { suffix }),
      summary_hint: t("inspCard.newAgentHint"),
      provider: { type: "custom_cli", model_hint: "", custom_command_template: "" },
      connector: {
        type: "local",
        endpoint: workerNodeId ? `${workerNodeId}://${id}` : "local://agent",
        host_env_id: null,
        probe_target: "python",
        credential_ref: "env:API_KEY",
      },
      visibility_depth: "2",
      base_prompt: "",
    };
    appState.data.inventory.agents.push(entity);
  } else if (kind === "project") {
    const id = `dir-${suffix}`;
    entity = {
      id,
      kind: "project",
      name: t("inspCard.newProjectName", { suffix }),
      summary_hint: t("inspCard.newProjectHint"),
      project_id: id,
      path: "",
      git_remote: "",
      integration_branch: "agent/integration",
      protected_branches: ["main", "master"],
      worktree_mode: true,
      task_language: defaultTaskLanguage(),
      base_prompt: "",
    };
    appState.data.inventory.projects.push(entity);
  } else {
    const id = `env-${suffix}`;
    const isLocalSlot = envType === "local" || envType === "wsl" || envType === "docker";
    entity = {
      id,
      kind: "env",
      name: isLocalSlot ? t("inspCard.newLocalEnvName", { suffix }) : t("inspCard.newExtServerName", { suffix }),
      summary_hint: isLocalSlot ? t("inspCard.newLocalEnvHint") : t("inspCard.newExtServerHint"),
      env_type: envType,
      host: "",
      port: isLocalSlot ? null : 22,
      os: "linux",
      worker_node_id: workerNodeId,
      credential_ref: "",
      work_dir: "",
      base_prompt: "",
    };
    appState.data.inventory.envs.push(entity);
  }

  if (placeOnProject || kind === "project") {
    placeCardOnCanvas(canvas, entity.id, kind);
  }
  appState.selection = { type: "card", id: entity.id };
  appState.inspectorTab = "config";
  scheduleSave();
  renderAll({ forceInspector: true });
  showToast(t("inspCard.cardCreatedToast", { name: entity.name }), "success");
}
