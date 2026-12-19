/* Topology Studio · GitHub connection (F67): device login, its live status, and the repositories it reaches.
 * Classic script sharing the global scope; loaded after integrations.js and before bootstrap.js. It builds its own
 * window, opens from the GitHub card on the Integrations page, and shows only what /api/live/github/* answered. */

const githubPanelState = {
  open: false,
  status: null, // the last answer of /api/live/github/status; null until the first one arrives
  statusError: "", // why the status could not be read
  actionError: "", // why the last button press failed
  busy: "", // "connect" | "cancel" | "disconnect" while that request is out
  repos: null, // the last answer of /api/live/github/repositories
  reposError: "",
  reposLoading: false,
  pollTimer: null,
};

const GITHUB_REASON_KEYS = {
  not_connected: "github.reason.not_connected",
  expired: "github.reason.expired",
  denied: "github.reason.denied",
  device_flow_disabled: "github.reason.device_flow_disabled",
  bad_client: "github.reason.bad_client",
  login_rejected: "github.reason.login_rejected",
  network: "github.reason.network",
  http_error: "github.reason.http_error",
  bad_response: "github.reason.bad_response",
  user_lookup_failed: "github.reason.user_lookup_failed",
  refresh_expired: "github.reason.refresh_expired",
  refresh_rejected: "github.reason.refresh_rejected",
  token_expired: "github.reason.token_expired",
  token_rejected: "github.reason.token_rejected",
  store_unreadable: "github.reason.store_unreadable",
  store_unwritable: "github.reason.store_unwritable",
  disabled: "github.reason.disabled",
};

/** Only an http(s) address becomes a link: the verification address comes from another server. */
function githubSafeUrl(url) {
  return /^https?:\/\/[^\s"'<>]+$/i.test(String(url || "")) ? String(url) : "";
}

/** Plain words for a reason code; an unknown code shows the server's own sentence. */
function githubReasonText(reason, fallback) {
  const key = GITHUB_REASON_KEYS[reason];
  return key ? t(key) : String(fallback || reason || "");
}

function githubErrorText(err) {
  const d = err && typeof err.detail === "object" && err.detail ? err.detail : null;
  return d ? githubReasonText(d.reason, d.message) : String(err?.message || err || "");
}

function githubTimeText(iso) {
  const d = new Date(iso);
  if (!iso || Number.isNaN(d.getTime())) return "";
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function githubLinkHtml(url, label, cls = "") {
  const safe = githubSafeUrl(url);
  if (!safe) return "";
  return `<a class="github-link ${cls}" href="${esc(safe)}" target="_blank" rel="noopener noreferrer">${esc(label)} ↗</a>`;
}

function githubNoticeHtml(text, tone = "danger") {
  return text ? `<div class="github-notice github-notice-${tone}" role="status">${esc(text)}</div>` : "";
}

function githubReposHtml(s) {
  if (s.reposLoading && !s.repos) return `<div class="muted github-repos-note">${esc(t("github.reposLoading"))}</div>`;
  if (s.reposError) {
    return `${githubNoticeHtml(t("github.reposFailed", { reason: s.reposError }))}
      <div class="action-row"><button type="button" class="btn btn-secondary btn-xs" data-github-action="repos">${esc(t("github.reposRetry"))}</button></div>`;
  }
  if (!s.repos) return "";
  const installs = s.repos.installations || [];
  if (!installs.length) return `<div class="muted github-repos-note">${esc(t("github.reposNone"))}</div>`;
  const groups = installs.map((inst) => {
    const repos = inst.repositories || [];
    const scope = inst.repository_selection === "all" ? t("github.selectionAll")
      : inst.repository_selection === "selected" ? t("github.selectionSelected") : "";
    const rows = repos.map((r) => `<li class="github-repo">
        <span class="github-repo-name" title="${esc(r.full_name)}">${esc(r.full_name)}</span>
        <span class="pill ${r.private ? "pill-stale" : ""}">${esc(r.private ? t("github.repoPrivate") : t("github.repoPublic"))}</span>
        ${r.can_push ? "" : `<span class="pill" title="${esc(t("github.repoReadOnlyTitle"))}">${esc(t("github.repoReadOnly"))}</span>`}
      </li>`).join("");
    return `<section class="github-account">
      <div class="github-account-head">
        <span class="github-account-name">${esc(inst.account || "-")}</span>
        <span class="muted">${esc([scope, t("github.repoCount", { count: repos.length })].filter(Boolean).join(" · "))}</span>
      </div>
      ${repos.length ? `<ul class="github-repo-list">${rows}</ul>` : `<div class="muted github-repos-note">${esc(t("github.accountEmpty"))}</div>`}
      ${inst.truncated ? githubNoticeHtml(t("github.reposTruncated", { shown: repos.length, total: inst.total_count }), "warn") : ""}
    </section>`;
  }).join("");
  const cut = s.repos.truncated
    ? githubNoticeHtml(t("github.accountsTruncated", { shown: installs.length, total: s.repos.total_count }), "warn") : "";
  return groups + cut;
}

/** The whole body of the window for a state; pure, so the tests can read every state without a browser. */
function githubPanelHtml(s) {
  const st = s.status;
  if (!st) {
    return s.statusError
      ? `${githubNoticeHtml(t("github.statusFailed", { reason: s.statusError }))}
         <div class="action-row"><button type="button" class="btn btn-secondary btn-sm" data-github-action="refresh">${esc(t("github.retryBtn"))}</button></div>`
      : `<div class="muted">${esc(t("github.statusLoading"))}</div>`;
  }
  const actionError = githubNoticeHtml(s.actionError);
  const busy = (name) => (s.busy === name ? " disabled" : "");

  if (st.enabled === false) {
    // Switched off on the Integrations page: nothing uses the login, so no list and no new login from here.
    const saved = st.login && (st.state === "connected" || st.state === "reconnect_needed");
    return `${actionError}
      ${githubNoticeHtml(t("github.offNotice"), "warn")}
      ${saved ? `<p class="github-lead">${esc(t("github.offSaved", { login: st.login }))}</p>
      <div class="action-row github-actions">
        <button type="button" class="btn btn-secondary btn-sm" data-github-action="disconnect"${busy("disconnect")}>${esc(t("github.forgetBtn"))}</button>
      </div>` : ""}`;
  }

  if (st.state === "pending") {
    const link = githubLinkHtml(st.verification_uri, t("github.openVerify"), "btn btn-primary btn-sm");
    const until = githubTimeText(st.code_expires_at);
    return `${actionError}
      <p class="github-lead">${esc(t("github.pendingLead"))}</p>
      <div class="github-code-row">
        <code id="github-user-code" class="github-code">${esc(st.user_code)}</code>
        <button type="button" class="btn btn-secondary btn-sm" data-github-action="copy">${esc(t("github.copyCode"))}</button>
      </div>
      <div class="action-row github-actions">
        ${link || `<span class="muted github-plain-address">${esc(t("github.verifyAddress", { address: st.verification_uri || "" }))}</span>`}
        <button type="button" class="btn btn-secondary btn-sm" data-github-action="cancel"${busy("cancel")}>${esc(t("github.cancelBtn"))}</button>
      </div>
      <div class="github-wait" role="status">
        <span class="github-wait-dot" aria-hidden="true"></span>
        <span>${esc(st.retrying ? t("github.waitingRetrying") : t("github.waiting"))}</span>
      </div>
      <p class="muted github-small">${esc(until ? t("github.pendingHint", { time: until }) : t("github.pendingHintNoTime"))}</p>`;
  }

  if (st.state === "connected") {
    const since = githubTimeText(st.connected_at);
    return `${actionError}
      <div class="github-connected">
        <span class="pill pill-synced">${esc(t("github.connectedPill"))}</span>
        <span class="github-login">${esc(st.login || t("github.loginUnknown"))}</span>
        ${since ? `<span class="muted github-small">${esc(t("github.connectedSince", { time: since }))}</span>` : ""}
      </div>
      <div class="github-section-head">
        <span>${esc(t("github.reposTitle"))}</span>
        <button type="button" class="btn btn-ghost btn-xs" data-github-action="repos"${s.reposLoading ? " disabled" : ""}>${esc(t("github.reposRefresh"))}</button>
      </div>
      <p class="muted github-small">${esc(t("github.reposHint"))}</p>
      <div class="github-repos">${githubReposHtml(s)}</div>
      <div class="action-row github-actions">
        ${githubLinkHtml(st.install_url, t("github.addRepos"), "btn btn-secondary btn-sm")}
        <button type="button" class="btn btn-danger btn-sm" data-github-action="disconnect"${busy("disconnect")}>${esc(t("github.disconnectBtn"))}</button>
      </div>
      <p class="muted github-small">${esc(t("github.disconnectHint"))} ${githubLinkHtml(st.revoke_url, t("github.revokeLink"))}</p>`;
  }

  // Not connected, a login that ended without connecting, or a saved login GitHub no longer accepts.
  const renew = st.state === "reconnect_needed";
  const ended = ["expired", "denied", "error"].includes(st.state);
  const why = renew || ended ? githubReasonText(st.reason, st.message) : "";
  const detail = ended && st.state === "error" && st.detail ? t("github.errorDetail", { detail: st.detail }) : "";
  return `${actionError}
    ${renew ? githubNoticeHtml(t("github.renewLead", { login: st.login || t("github.loginUnknown"), reason: why }), "warn") : ""}
    ${ended ? githubNoticeHtml([why, detail].filter(Boolean).join(" "), st.state === "error" ? "danger" : "warn") : ""}
    ${renew ? "" : `<p class="github-lead">${esc(t("github.notConnectedLead"))}</p>`}
    <ul class="github-facts">
      <li>${esc(t("github.factCode"))}</li>
      <li>${esc(t("github.factRepos"))}</li>
      <li>${esc(t("github.factStore"))}</li>
    </ul>
    <div class="action-row github-actions">
      <button type="button" class="btn btn-primary btn-sm" data-github-action="connect"${busy("connect")}>${esc(
        s.busy === "connect" ? t("github.connecting") : renew || ended ? t("github.connectAgainBtn") : t("github.connectBtn"))}</button>
      ${renew ? `<button type="button" class="btn btn-secondary btn-sm" data-github-action="disconnect"${busy("disconnect")}>${esc(t("github.forgetBtn"))}</button>` : ""}
    </div>`;
}

/* ---------------- choosing a repository in the new-project dialog ---------------- */

/** A project ID proposed from a repository's name by the Broker's own rule (2 to 32 of a-z 0-9 _ -, starting with a
 *  letter or digit), and not one of `taken`. "" when the name leaves nothing usable: the field then stays empty. */
function githubProposedProjectId(fullName, taken = []) {
  const base = String(fullName || "").split("/").pop().toLowerCase().replace(/\.git$/, "")
    .replace(/[^a-z0-9_-]+/g, "-").replace(/^[^a-z0-9]+/, "").slice(0, 32).replace(/-+$/, "");
  if (!/^[a-z0-9][a-z0-9_-]{1,31}$/.test(base)) return "";
  if (!taken.includes(base)) return base;
  for (let n = 2; n < 100; n += 1) {
    const candidate = `${base.slice(0, 31 - String(n).length)}-${n}`;
    if (!taken.includes(candidate)) return candidate;
  }
  return "";
}

/** What choosing `repo` puts into the new-project form: its address and default branch always; an ID and a name
 *  only where the operator has typed none (`current`), so a choice never overwrites what was typed. */
function githubPickedFields(repo, current = {}, taken = []) {
  return {
    url: repo.clone_url,
    branch: repo.default_branch || "",
    id: current.id || githubProposedProjectId(repo.full_name, taken),
    name: current.name || String(repo.full_name || "").split("/").pop(),
  };
}

/** The list of a listing: one group per account, each repository a button, and a note wherever GitHub has more
 *  than was read. `view.filter` keeps the repositories whose name contains it. Pure. */
function githubPickerListHtml(view) {
  if (view.loading) return `<div class="muted github-repos-note">${esc(t("github.reposLoading"))}</div>`;
  if (view.error) return githubNoticeHtml(t("github.reposFailed", { reason: view.error }));
  const installs = view.repos?.installations || [];
  if (!installs.some((inst) => (inst.repositories || []).length)) {
    return `<div class="muted github-repos-note">${esc(t("pd.github.none"))}</div>`;
  }
  const needle = String(view.filter || "").trim().toLowerCase();
  let shownTotal = 0;
  const groups = installs.map((inst) => {
    const repos = inst.repositories || [];
    const shown = repos.filter((r) => !needle || String(r.full_name).toLowerCase().includes(needle));
    shownTotal += shown.length;
    if (!shown.length && !inst.truncated) return "";
    const rows = shown.map((r) => `<li><button type="button" class="github-pick-repo" data-github-repo="${esc(r.full_name)}" title="${esc(r.full_name)}">
        <span class="github-repo-name">${esc(r.full_name)}</span>
        <span class="pill ${r.private ? "pill-stale" : ""}">${esc(r.private ? t("github.repoPrivate") : t("github.repoPublic"))}</span>
        ${r.can_push ? "" : `<span class="pill github-pick-readonly">${esc(t("pd.github.readOnly"))}</span>`}
      </button></li>`).join("");
    return `<section class="github-pick-account">
      <div class="github-account-head">
        <span class="github-account-name">${esc(inst.account || "-")}</span>
        <span class="muted">${esc(t("github.repoCount", { count: shown.length }))}</span>
      </div>
      ${rows ? `<ul class="github-pick-list">${rows}</ul>` : ""}
      ${inst.truncated ? githubNoticeHtml(t("github.reposTruncated", { shown: repos.length, total: inst.total_count }), "warn") : ""}
    </section>`;
  }).join("");
  const none = shownTotal ? "" : `<div class="muted github-repos-note">${esc(t("pd.github.noMatch", { filter: String(view.filter || "").trim() }))}</div>`;
  const cut = view.repos.truncated
    ? githubNoticeHtml(t("github.accountsTruncated", { shown: installs.length, total: view.repos.total_count }), "warn") : "";
  return groups + none + cut;
}

/** The picker in the new-project dialog for a state. `view.item` is GitHub's entry of /api/live/integrations.
 *  Switched off (or not known yet): nothing at all, the address is typed by hand. Not connected: one line that
 *  opens the Integrations window. Connected: a button, and the list once it is opened. Pure. */
function githubPickerHtml(view) {
  const item = view.item;
  if (!item || item.enabled === false) return "";
  const st = item.status || {};
  const account = st.account || t("github.loginUnknown");
  if (st.state !== "connected") {
    const text = st.state === "needs_reconnect" ? t("pd.github.reconnect", { account }) : t("pd.github.notConnected");
    return `<div class="github-pick-line">
      <span class="muted">${esc(text)}</span>
      <button type="button" class="btn btn-secondary btn-xs" data-github-pick="integrations">${esc(t("pd.github.openIntegrations"))}</button>
    </div>`;
  }
  const picked = view.picked
    ? `<div class="github-pick-picked${view.picked.can_push ? "" : " is-warn"}" role="status">${esc(t(view.picked.can_push ? "pd.github.picked" : "pd.github.pickedReadOnly", { repo: view.picked.full_name }))}</div>`
    : "";
  if (!view.open) {
    return `<div class="github-pick-line">
      <button type="button" class="btn btn-secondary btn-sm" data-github-pick="open">${esc(t("pd.github.chooseBtn"))}</button>
      <span class="muted">${esc(t("pd.github.connectedAs", { account }))}</span>
    </div>${picked}`;
  }
  return `<div class="github-pick-panel">
      <div class="github-pick-head">
        <input id="pd-github-filter" class="input" type="search" spellcheck="false" autocomplete="off" value="${esc(view.filter || "")}"
          placeholder="${esc(t("pd.github.filterPlaceholder"))}" aria-label="${esc(t("pd.github.filterAria"))}" />
        <button type="button" class="btn btn-ghost btn-xs" data-github-pick="reload"${view.loading ? " disabled" : ""}>${esc(t("pd.github.reload"))}</button>
        <button type="button" class="btn btn-ghost btn-xs" data-github-pick="close">${esc(t("pd.github.close"))}</button>
      </div>
      <div id="pd-github-list" class="github-pick-body">${githubPickerListHtml(view)}</div>
    </div>${picked}`;
}

/** The picker's behaviour in `slot`. The list is read from the Broker when it is opened and when "read again" is
 *  pressed; nothing polls. `onPick(repo)` gets the chosen repository; `onStale()` is called when reading failed, so
 *  the caller can read the integration's state again (the login may need connecting again). */
function createGithubRepoPicker(slot, { onPick, onStale }) {
  const view = { item: null, open: false, loading: false, error: "", repos: null, filter: "", picked: null };
  const render = () => {
    slot.innerHTML = githubPickerHtml(view);
    slot.classList.toggle("hidden", !slot.innerHTML);
  };
  const load = async () => {
    view.loading = true;
    view.error = "";
    render();
    try {
      view.repos = await apiFetch("/api/live/github/repositories", { cache: "no-store" });
    } catch (err) {
      view.repos = null;
      view.error = githubErrorText(err);
    }
    view.loading = false;
    render();
    if (view.error) onStale?.();
    else slot.querySelector("#pd-github-filter")?.focus();
  };
  slot.addEventListener("click", (event) => {
    const action = event.target.closest("[data-github-pick]")?.dataset.githubPick;
    if (action === "integrations") {
      openIntegrationsPage();
    } else if (action === "open") {
      view.open = true;
      view.filter = "";
      load();
    } else if (action === "reload") {
      load();
    } else if (action === "close") {
      view.open = false;
      render();
    } else {
      const name = event.target.closest("[data-github-repo]")?.dataset.githubRepo;
      const repo = (view.repos?.installations || []).flatMap((inst) => inst.repositories || []).find((r) => r.full_name === name);
      if (!repo) return;
      view.picked = repo;
      view.open = false;
      render();
      onPick(repo);
    }
  });
  slot.addEventListener("input", (event) => {
    if (event.target.id !== "pd-github-filter") return;
    view.filter = event.target.value;
    // Only the list is redrawn: the field being typed in keeps its focus.
    slot.querySelector("#pd-github-list").innerHTML = githubPickerListHtml(view);
  });
  return {
    /** Take the integration's entry as just read; a login that is no longer usable closes the list. */
    setItem(item) {
      view.item = item || null;
      if (!item || item.enabled === false || item.status?.state !== "connected") {
        view.open = false;
        view.picked = null;
        view.repos = null;
      }
      render();
    },
    /** The address was changed by hand: the "chose <repo>" line is no longer true. */
    addressChanged(address) {
      if (!view.picked || view.picked.clone_url === address) return;
      view.picked = null;
      render();
    },
    /** The project exists now: there is nothing left to choose. */
    remove() {
      view.item = null;
      render();
    },
  };
}

function ensureGithubModal() {
  let modal = document.getElementById("github-modal");
  if (modal) return modal;
  modal = document.createElement("div");
  modal.id = "github-modal";
  modal.className = "modal-backdrop hidden";
  modal.setAttribute("role", "dialog");
  modal.setAttribute("aria-modal", "true");
  modal.setAttribute("aria-labelledby", "github-modal-title");
  modal.innerHTML = `<div class="modal-card github-modal-card">
      <div class="modal-header">
        <div>
          <h2 id="github-modal-title" class="modal-title"></h2>
          <p id="github-modal-sub" class="modal-sub"></p>
        </div>
        <button id="btn-close-github" type="button" class="btn-icon">✕</button>
      </div>
      <div id="github-modal-body" class="github-modal-body"></div>
    </div>`;
  document.body.appendChild(modal);
  modal.addEventListener("click", (e) => {
    if (e.target === modal) closeGithubPanel();
  });
  modal.querySelector("#btn-close-github").addEventListener("click", closeGithubPanel);
  modal.querySelector("#github-modal-body").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-github-action]");
    if (btn && !btn.disabled) githubPanelAction(btn.dataset.githubAction);
  });
  return modal;
}

function renderGithubPanel() {
  if (!githubPanelState.open) return;
  const modal = ensureGithubModal();
  modal.querySelector("#github-modal-title").textContent = t("github.title");
  modal.querySelector("#github-modal-sub").textContent = t("github.sub");
  modal.querySelector("#btn-close-github").setAttribute("aria-label", t("github.closeAria"));
  modal.querySelector("#github-modal-body").innerHTML = githubPanelHtml(githubPanelState);
}

function githubSchedulePoll() {
  clearTimeout(githubPanelState.pollTimer);
  githubPanelState.pollTimer = null;
  if (githubPanelState.open && githubPanelState.status?.state === "pending") {
    githubPanelState.pollTimer = setTimeout(githubRefreshStatus, 2000);
  }
}

/** Take a status answer: show it, load the repositories when it has just become "connected", keep polling while waiting. */
function githubApplyStatus(status) {
  const s = githubPanelState;
  const was = s.status?.state;
  s.status = status;
  s.statusError = "";
  const usable = status.state === "connected" && status.enabled !== false;
  if (!usable) {
    s.repos = null;
    s.reposError = "";
  }
  renderGithubPanel();
  githubSchedulePoll();
  if (usable && was !== "connected") githubLoadRepos();
  // The Integrations page under this window shows the same connection: keep it true.
  if (was !== status.state && typeof integrationsState !== "undefined" && integrationsState.open) refreshIntegrations();
}

async function githubRefreshStatus() {
  try {
    githubApplyStatus(await apiFetch("/api/live/github/status", { cache: "no-store" }));
  } catch (err) {
    // The last status that was read stays on screen while waiting; otherwise say the status is unknown.
    if (githubPanelState.status?.state !== "pending") githubPanelState.status = null;
    githubPanelState.statusError = githubErrorText(err);
    renderGithubPanel();
    githubSchedulePoll();
  }
}

async function githubLoadRepos() {
  const s = githubPanelState;
  s.reposLoading = true;
  s.reposError = "";
  renderGithubPanel();
  try {
    s.repos = await apiFetch("/api/live/github/repositories", { cache: "no-store" });
  } catch (err) {
    s.repos = null;
    s.reposError = githubErrorText(err);
  }
  s.reposLoading = false;
  renderGithubPanel();
  // "Connect again" is decided by the server while it lists: read what it now says.
  if (s.reposError && s.open) githubRefreshStatus();
}

async function githubPost(busy, url) {
  const s = githubPanelState;
  s.busy = busy;
  s.actionError = "";
  renderGithubPanel();
  try {
    const answer = await apiFetch(url, { method: "POST", body: "{}" });
    s.busy = "";
    githubApplyStatus(answer);
  } catch (err) {
    s.busy = "";
    s.actionError = githubErrorText(err);
    renderGithubPanel();
  }
}

function githubPanelAction(action) {
  const s = githubPanelState;
  if (action === "connect") return githubPost("connect", "/api/live/github/login");
  if (action === "cancel") return githubPost("cancel", "/api/live/github/login/cancel");
  if (action === "disconnect") {
    if (s.status?.login && !confirm(t("github.disconnectConfirm", { login: s.status.login || "" }))) return null;
    return githubPost("disconnect", "/api/live/github/disconnect");
  }
  if (action === "repos") return githubLoadRepos();
  if (action === "refresh") return githubRefreshStatus();
  if (action === "copy" && s.status?.user_code) return copyTextWithToast(s.status.user_code, t("github.codeLabel"));
  return null;
}

function openGithubPanel() {
  const s = githubPanelState;
  s.open = true;
  s.actionError = "";
  // Nothing from the last time it was open is shown as current: the status and the list are read again.
  s.status = null;
  s.statusError = "";
  s.repos = null;
  s.reposError = "";
  const modal = ensureGithubModal();
  document.body.appendChild(modal); // above whatever window it was opened from
  modal.classList.remove("hidden");
  renderGithubPanel();
  return githubRefreshStatus();
}

function closeGithubPanel() {
  githubPanelState.open = false;
  clearTimeout(githubPanelState.pollTimer);
  githubPanelState.pollTimer = null;
  document.getElementById("github-modal")?.classList.add("hidden");
}

// Opened from its card on the Integrations page (integrations.js).
if (typeof registerIntegrationPanel === "function") registerIntegrationPanel("github", openGithubPanel);
