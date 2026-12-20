/* Topology Studio · Integrations page (F67): one card per built-in integration, drawn only from what
 * /api/live/integrations answered. An integration's own window registers itself with registerIntegrationPanel().
 * Classic script sharing the global scope; loaded before the integrations' own files and bootstrap.js. */

const integrationsState = {
  open: false,
  list: null, // the last answer; null until the first one arrives
  error: "", // why the list could not be read, or why a switch failed
  busy: "", // the id whose switch is being saved
  pollTimer: null,
};

const integrationPanels = {};

/** An integration's own file calls this: `open` shows its window. */
function registerIntegrationPanel(id, open) {
  integrationPanels[id] = open;
}

const INTEGRATION_STATE_KEYS = {
  not_connected: "integrations.state.not_connected",
  connecting: "integrations.state.connecting",
  connected: "integrations.state.connected",
  needs_reconnect: "integrations.state.needs_reconnect",
  error: "integrations.state.error",
};

/** Plain words for a reason: the integration's own text for the code when it has one, else the server's sentence. */
function integrationReasonText(item) {
  const st = item.status || {};
  if (!st.reason) return "";
  const key = `${item.id}.reason.${st.reason}`;
  const own = t(key, { detail: String(st.message || "") });
  return own !== key ? own : String(st.message || st.reason);
}

/** An integration that is not a login names its states and its button itself (`integration.<id>.…`). */
function integrationOwnText(id, name, fallback) {
  const own = t(`integration.${id}.${name}`);
  return own !== `integration.${id}.${name}` ? own : t(fallback);
}

function integrationCardHtml(item, busy = "") {
  const st = item.status || {};
  const on = item.enabled !== false;
  const hasLogin = Boolean(st.account) && (st.state === "connected" || st.state === "needs_reconnect");
  const tone = { connected: "pill-synced", needs_reconnect: "pill-stale", error: "pill-stale" }[st.state] || "";
  const stateText = integrationOwnText(item.id, `state.${st.state}`, INTEGRATION_STATE_KEYS[st.state] || "integrations.state.unknown");
  const pill = on
    ? `<span class="pill ${tone}">${esc(stateText)}</span>${st.state === "connected" && st.account ? `<span class="integration-account">${esc(st.account)}</span>` : ""}`
    : `<span class="pill">${esc(t("integrations.off"))}</span>`;
  const reason = on && st.state !== "connected" && st.state !== "connecting" ? integrationReasonText(item) : "";
  const offNote = on ? "" : hasLogin ? t("integrations.offNoteSaved", { account: st.account }) : t("integrations.offNote");
  return `<section class="integration-card${on ? "" : " is-off"}" data-integration-id="${esc(item.id)}">
    <div class="integration-head">
      <span class="integration-name">${esc(t(item.name_key))}</span>
      <span class="integration-status">${pill}</span>
    </div>
    <p class="integration-desc">${esc(t(item.description_key))}</p>
    ${reason ? `<p class="integration-note">${esc(reason)}</p>` : ""}
    ${offNote ? `<p class="integration-note">${esc(offNote)}</p>` : ""}
    <div class="integration-foot">
      <label class="integration-switch">
        <input type="checkbox" data-integration-toggle="${esc(item.id)}"${on ? " checked" : ""}${busy === item.id ? " disabled" : ""} />
        <span>${esc(t("integrations.enabledLabel"))}</span>
      </label>
      ${integrationPanels[item.id] ? `<button type="button" class="btn btn-secondary btn-sm" data-integration-open="${esc(item.id)}">${esc(
        on && st.state === "not_connected" ? integrationOwnText(item.id, "connectBtn", "integrations.connectBtn") : t("integrations.openBtn"))}</button>` : ""}
    </div>
  </section>`;
}

/** The page body for a state; pure, so the tests can read it without a browser. */
function integrationsPageHtml(s) {
  const error = s.error ? `<div class="github-notice github-notice-danger" role="status">${esc(s.error)}</div>` : "";
  if (!s.list) {
    return s.error
      ? `${error}<div class="action-row"><button type="button" class="btn btn-secondary btn-sm" data-integrations-refresh>${esc(t("integrations.retryBtn"))}</button></div>`
      : `<div class="muted">${esc(t("integrations.loading"))}</div>`;
  }
  return error + s.list.map((item) => integrationCardHtml(item, s.busy)).join("");
}

function ensureIntegrationsModal() {
  let modal = document.getElementById("integrations-modal");
  if (modal) return modal;
  modal = document.createElement("div");
  modal.id = "integrations-modal";
  modal.className = "modal-backdrop hidden";
  modal.setAttribute("role", "dialog");
  modal.setAttribute("aria-modal", "true");
  modal.setAttribute("aria-labelledby", "integrations-modal-title");
  modal.innerHTML = `<div class="modal-card integrations-modal-card">
      <div class="modal-header">
        <div>
          <h2 id="integrations-modal-title" class="modal-title"></h2>
          <p id="integrations-modal-sub" class="modal-sub"></p>
        </div>
        <button id="btn-close-integrations" type="button" class="btn-icon">✕</button>
      </div>
      <div id="integrations-modal-body" class="integrations-modal-body"></div>
    </div>`;
  document.body.appendChild(modal);
  modal.addEventListener("click", (e) => {
    if (e.target === modal) closeIntegrationsPage();
  });
  modal.querySelector("#btn-close-integrations").addEventListener("click", closeIntegrationsPage);
  const body = modal.querySelector("#integrations-modal-body");
  body.addEventListener("click", (e) => {
    const open = e.target.closest("[data-integration-open]");
    if (open) integrationPanels[open.dataset.integrationOpen]?.();
    else if (e.target.closest("[data-integrations-refresh]")) refreshIntegrations();
  });
  body.addEventListener("change", (e) => {
    const toggle = e.target.closest("[data-integration-toggle]");
    if (toggle) setIntegrationEnabled(toggle.dataset.integrationToggle, toggle.checked);
  });
  return modal;
}

/** A connection being made finishes elsewhere (on the service's own site): keep reading until none is under way. */
function integrationsSchedulePoll() {
  const s = integrationsState;
  clearTimeout(s.pollTimer);
  s.pollTimer = null;
  if (s.open && (s.list || []).some((item) => item.status?.state === "connecting")) {
    s.pollTimer = setTimeout(refreshIntegrations, 3000);
  }
}

function renderIntegrationsPage() {
  integrationsSchedulePoll();
  if (!integrationsState.open) return;
  const modal = ensureIntegrationsModal();
  modal.querySelector("#integrations-modal-title").textContent = t("integrations.title");
  modal.querySelector("#integrations-modal-sub").textContent = t("integrations.sub");
  modal.querySelector("#btn-close-integrations").setAttribute("aria-label", t("integrations.closeAria"));
  modal.querySelector("#integrations-modal-body").innerHTML = integrationsPageHtml(integrationsState);
}

async function refreshIntegrations() {
  const s = integrationsState;
  try {
    s.list = (await apiFetch("/api/live/integrations", { cache: "no-store" })).integrations || [];
    s.error = "";
  } catch (err) {
    s.list = null; // what was on screen may no longer be true
    s.error = t("integrations.loadFailed", { reason: String(err?.message || err) });
  }
  renderIntegrationsPage();
}

async function setIntegrationEnabled(id, enabled) {
  const s = integrationsState;
  s.busy = id;
  try {
    const answer = await apiFetch(`/api/live/integrations/${encodeURIComponent(id)}/enabled`, {
      method: "POST", body: JSON.stringify({ enabled: Boolean(enabled) }),
    });
    s.list = answer.integrations || [];
    s.error = "";
  } catch (err) {
    s.error = t("integrations.switchFailed", { reason: String(err?.message || err) });
  }
  s.busy = "";
  renderIntegrationsPage(); // on failure this draws the switch back where the server still has it
}

function openIntegrationsPage() {
  integrationsState.open = true;
  const modal = ensureIntegrationsModal();
  document.body.appendChild(modal); // above the window it was opened from (the new-project dialog, say)
  modal.classList.remove("hidden");
  renderIntegrationsPage();
  return refreshIntegrations();
}

function closeIntegrationsPage() {
  integrationsState.open = false;
  integrationsSchedulePoll();
  document.getElementById("integrations-modal")?.classList.add("hidden");
  // A window that shows what an integration offers (the new-project dialog) reads its state again now.
  if (typeof CustomEvent === "function") document.dispatchEvent?.(new CustomEvent("bswat:integrations-closed"));
}

function bindIntegrationsPage() {
  document.getElementById("btn-integrations")?.addEventListener("click", () => openIntegrationsPage());
  document.getElementById("btn-phone-integrations")?.addEventListener("click", () => {
    document.getElementById("phone-overflow-menu")?.classList.add("hidden");
    document.getElementById("btn-phone-more")?.setAttribute("aria-expanded", "false");
    openIntegrationsPage();
  });
}

if (typeof document !== "undefined" && typeof document.addEventListener === "function") {
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", bindIntegrationsPage);
  else bindIntegrationsPage();
}
