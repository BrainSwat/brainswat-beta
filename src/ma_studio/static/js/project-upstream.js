/* Topology Studio · A project's upstream repository (F67): host tokens, sync from the upstream, push the result
   branch. Classic script sharing the global scope; load order is set in index.html. */

const UPSTREAM_ERROR_CODES = new Set([
  "invalid_address", "credential_in_address", "unreachable", "auth_required", "auth_failed", "not_found",
  "branch_not_found", "branch_required", "empty_repository", "invalid_branch", "timeout", "not_fast_forward",
  "protected_target", "push_rejected", "git_error", "login_no_access", "login_reconnect", "protocol_rewritten",
]);

/** How Studio names an integration the Broker mentions by its id (a login's, in a refusal or a token state). */
function integrationName(id) {
  const key = `integration.${id}.name`;
  const name = t(key);
  return name === key ? String(id || "") : name;
}

/** A refusal from the Broker in the reader's language: the code picks the sentence, and what git itself said
 *  (already without credentials) follows in brackets. When a login is involved the Broker says whose (`integration`,
 *  `account`) and the page where its reach is changed (`access_url`). Anything without a known code is shown as the
 *  Broker wrote it. */
function upstreamErrorText(error) {
  const info = error?.detail && typeof error.detail === "object" ? error.detail : error || {};
  if (!UPSTREAM_ERROR_CODES.has(info.code)) return info.message || error?.message || String(error || "");
  // Connecting is named as a way in only when a switched-on integration speaks for the host.
  const key = info.code === "auth_required" && info.integration ? "upstream.err.auth_required_login" : `upstream.err.${info.code}`;
  const text = t(key, { name: integrationName(info.integration), account: info.account || "", url: info.access_url || "" });
  return info.detail ? t("upstream.err.withDetail", { text, detail: info.detail }) : text;
}

/** The host a token for this address is stored under, as the Broker derives it; "" for a local path or while the
 *  address is incomplete. */
function upstreamHostOf(address) {
  try {
    const url = new URL(String(address || "").trim());
    return url.protocol === "https:" || url.protocol === "http:" ? url.host.toLowerCase() : "";
  } catch {
    return "";
  }
}

function upstreamDay(iso) {
  return String(iso || "").slice(0, 10);
}

/** What git uses for the host, as the Broker says it: a stored token (since <day>), a login (whose, since when), the
 *  GitHub PR token file, or nothing. Never the token itself, the Broker does not send it. */
function upstreamTokenStateText(host, credential) {
  if (!host) return t("upstream.tokenNotNeeded");
  const login = credential?.login;
  const who = { host, name: integrationName(login?.integration), account: login?.account || "" };
  if (!credential?.set) {
    if (login?.state === "needs_reconnect") return t("upstream.tokenLoginReconnect", who);
    return login ? t("upstream.tokenNoneLogin", who) : t("upstream.tokenNone", { host });
  }
  if (credential.source === "integration") return t("upstream.tokenFromLogin", { ...who, day: upstreamDay(credential.set_at) });
  if (credential.source === "github_pr") return t("upstream.tokenFromPrFile", { host });
  return t("upstream.tokenSet", { host, day: upstreamDay(credential.set_at) });
}

/** Only a token stored for the host can be removed from here: a login is managed in Integrations, and the GitHub PR
 *  token file is the operator's own file. */
function upstreamTokenRemovable(credential) {
  return Boolean(credential?.set) && credential.source !== "github_pr" && credential.source !== "integration";
}

/** Poll the project's upstream job until it is done; resolves to its result, or null once nobody waits for it. */
async function upstreamWaitJob(projectId, onStep = () => {}, stillWanted = () => true) {
  const url = `/api/live/projects/${encodeURIComponent(projectId)}/upstream/job`;
  for (;;) {
    if (!stillWanted()) return null;
    const job = (await apiFetch(url, { cache: "no-store" })).job;
    if (!job) return { outcome: "failed", code: "", message: t("upstream.jobLost") };
    if (job.status !== "running") return job.result || {};
    onStep(job.step);
    await new Promise((resolve) => setTimeout(resolve, 700));
  }
}

/* ---------------- the upstream block of the project inspector ---------------- */

function upstreamOfProject(projectId) {
  const project = (appState.live.projects || []).find((p) => p.project_id === projectId);
  return project?.config?.upstream || null;
}

/** B136: what the project's code comes from. Syncing from it is the inspector's one "Sync ↓" (sync.js); pushing the
 *  result branch and the host token are in its Settings. */
function upstreamBlockHtml(projectId) {
  const upstream = upstreamOfProject(projectId);
  if (!upstream) return "";
  return `<div class="inspector-source-note" id="project-upstream" data-project-id="${esc(projectId)}">
    <div class="muted text-xs" id="project-upstream-note">${esc(t("upstream.note", { url: upstream.url, branch: upstream.branch }))}</div>
  </div>`;
}

/** Push the integration branch's commit to a branch of its own on the upstream (never its main branch): kept in
 *  Settings because it is the only way out where no pull request can be opened (another host, PRs switched off). */
function upstreamPushHtml(projectId, enabled) {
  if (!upstreamOfProject(projectId)) return "";
  return `<div class="form-group" id="project-upstream-push">
    <div class="muted text-xs" style="margin-bottom:4px">${esc(t("upstream.pushHint"))}</div>
    <button type="button" id="btn-upstream-push" class="btn btn-secondary btn-sm" ${enabled ? "" : "disabled"}>${esc(t("upstream.pushBtn"))}</button>
  </div>`;
}

/** The host token of an upstream reached over HTTP(S): whether one is stored, and a write-only field to set,
 *  replace or remove it. A local path has none. */
function upstreamTokenHtml(projectId, enabled) {
  const host = upstreamHostOf(upstreamOfProject(projectId)?.url);
  if (!host) return "";
  const off = enabled ? "" : "disabled";
  return `<div class="upstream-token" id="project-upstream-token" data-project-id="${esc(projectId)}">
    <div class="muted text-xs" id="project-upstream-token-state"></div>
    <div class="upstream-token-row">
      <input id="inp-upstream-token" class="input" type="password" autocomplete="off" spellcheck="false" placeholder="${esc(t("upstream.tokenPlaceholder"))}" aria-label="${esc(t("upstream.tokenLabel", { host }))}" ${off} />
      <button type="button" id="btn-upstream-token-save" class="btn btn-secondary btn-sm" ${off}>${esc(t("upstream.tokenSave"))}</button>
      <button type="button" id="btn-upstream-token-remove" class="btn btn-secondary btn-sm hidden" ${off}>${esc(t("upstream.tokenRemove"))}</button>
    </div>
  </div>`;
}

/** Put what is known now into the block without re-rendering it (a token being typed stays). */
function patchUpstreamBlock() {
  const box = document.getElementById("project-upstream");
  if (!box) return;
  const projectId = box.dataset.projectId;
  const view = appState.live.upstreamView?.projectId === projectId ? appState.live.upstreamView : null;
  const tokenEl = document.getElementById("project-upstream-token-state");
  if (tokenEl) {
    const host = upstreamHostOf(upstreamOfProject(projectId)?.url);
    const credential = view?.data?.credential;
    tokenEl.textContent = view?.data ? upstreamTokenStateText(host, credential) : "";
    document.getElementById("btn-upstream-token-remove")?.classList.toggle("hidden", !upstreamTokenRemovable(credential));
  }
}

/** Ask the Broker for the project's upstream, and (with `check`) have it look at the upstream now. Called when the
 *  operator opens the project or presses a button; nothing polls. */
async function loadUpstreamView(projectId, { check = true } = {}) {
  const view = { projectId, loading: true, data: appState.live.upstreamView?.projectId === projectId ? appState.live.upstreamView.data : null, error: "" };
  appState.live.upstreamView = view;
  patchUpstreamBlock();
  try {
    view.data = await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/upstream${check ? "?check=true" : ""}`, { cache: "no-store" });
  } catch (err) {
    view.error = err.message;
  }
  view.loading = false;
  if (appState.live.upstreamView === view) patchUpstreamBlock();
  // The token that opens pull requests follows the same order: what the PR card says is read again too.
  if (typeof refreshGithubPrView === "function") refreshGithubPrView(projectId);
}

// The Integrations window changes what git uses for a host (a login connected, disconnected, switched off): when
// it closes, the project open in the inspector says what holds now instead of what held when it was opened.
document.addEventListener("bswat:integrations-closed", () => {
  const projectId = document.getElementById("project-upstream")?.dataset.projectId;
  if (projectId && appState.live.upstreamView?.projectId === projectId) {
    loadUpstreamView(projectId, { check: false });
    if (typeof refreshSyncPlan === "function") refreshSyncPlan(projectId);
  }
  else if (document.getElementById("github-pr-form") && appState.live.githubPrView) refreshGithubPrView(appState.live.githubPrView.projectId);
});

function bindUpstreamBlock(entity, setFeedback) {
  const box = document.getElementById("project-upstream");
  if (!box) {
    return;
  }
  const projectId = box.dataset.projectId;
  const upstream = upstreamOfProject(projectId);
  const host = upstreamHostOf(upstream.url);
  // Opening the project asks once which token git uses (the sync plan looks at the upstream itself); re-renders of
  // the same open inspector reuse the answer.
  if (appState.live.upstreamView?.projectId !== projectId) {
    if (appState.live.connected) loadUpstreamView(projectId, { check: false });
  } else {
    patchUpstreamBlock();
  }
  const ownButtons = () => (document.getElementById("project-upstream")?.dataset.projectId === projectId
    ? [...document.querySelectorAll("#project-upstream-push button, #project-upstream-token button")] : []);
  const run = async (button, busyKey, idleKey, action) => {
    ownButtons().forEach((b) => { b.disabled = true; });
    button.textContent = t(busyKey);
    try {
      await action();
    } catch (err) {
      const message = upstreamErrorText(err);
      setFeedback(false, message);
      showToast(message, "error");
    } finally {
      // A re-rendered inspector has fresh buttons: look them up again.
      ownButtons().forEach((b) => { b.disabled = false; });
      const current = ownButtons().find((b) => b.id === button.id);
      if (current) current.textContent = t(idleKey);
    }
  };
  const job = async (action, body) => {
    await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/upstream/${action}`, { method: "POST", ...(body ? { body: JSON.stringify(body) } : {}) });
    return upstreamWaitJob(projectId, (step) => setFeedback(true, t(`upstream.step.${step}`)));
  };
  document.getElementById("btn-upstream-push")?.addEventListener("click", (event) =>
    run(event.currentTarget, "upstream.pushing", "upstream.pushBtn", async () => {
      const res = await job("push");
      const sha = String(res.commit || "").slice(0, 8);
      if (res.outcome === "rejected") throw { message: t("upstream.pushRejected", { branch: res.branch, reason: res.message }) };
      if (res.outcome !== "pushed" && res.outcome !== "up_to_date") throw res;
      const message = t(res.outcome === "pushed" ? "upstream.pushed" : "upstream.pushUpToDate", { branch: res.branch, sha });
      setFeedback(true, message);
      showToast(message, "success");
    }));
  document.getElementById("btn-upstream-token-save")?.addEventListener("click", (event) =>
    run(event.currentTarget, "upstream.tokenSaving", "upstream.tokenSave", async () => {
      const input = document.getElementById("inp-upstream-token");
      const token = input.value.trim();
      if (!token) throw { message: t("upstream.tokenEmpty") };
      // The address, not a host worked out here: the Broker derives the host exactly as it does when it runs git.
      await apiFetch("/api/live/git-credentials", { method: "PUT", body: JSON.stringify({ url: upstream.url, token }) });
      input.value = "";
      showToast(t("upstream.tokenSaved", { host }), "success");
      await loadUpstreamView(projectId, { check: false });
      if (typeof refreshSyncPlan === "function") refreshSyncPlan(projectId);
    }));
  document.getElementById("btn-upstream-token-remove")?.addEventListener("click", (event) => {
    if (!confirm(t("upstream.tokenRemoveConfirm", { host }))) return;
    run(event.currentTarget, "upstream.tokenRemove", "upstream.tokenRemove", async () => {
      const stored = appState.live.upstreamView?.data?.credential?.host || host;
      await apiFetch(`/api/live/git-credentials/${encodeURIComponent(stored)}`, { method: "DELETE" });
      showToast(t("upstream.tokenRemoved", { host }), "success");
      await loadUpstreamView(projectId, { check: false });
    });
  });
}

/** Fetch the recorded upstream again for a project that still has no code (the first fetch failed, or the Broker
 *  restarted during it). */
async function retryUpstreamImport(projectId, button) {
  if (button) button.disabled = true;
  try {
    await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/import`, { method: "POST", body: JSON.stringify({ source: "url" }) });
    const res = await upstreamWaitJob(projectId);
    if (res.outcome !== "imported") throw res;
    showToast(t("upstream.imported", { branch: res.branch, sha: String(res.commit || "").slice(0, 8) }), "success");
  } catch (err) {
    showToast(t("upstream.importFailed", { message: upstreamErrorText(err) }), "error");
  }
  await refreshLiveSnapshot({ silent: true });
  renderAll({ forceInspector: true });
}
