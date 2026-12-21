/* Topology Studio · Phone notifications (OBS-08): save the address of a chat bot, send it a test message, remove it.
 * Opens from its card on the Integrations page. The server never returns the address, so it is not shown again.
 * Classic script sharing the global scope; loaded after github-panel.js and before bootstrap.js. */

const NOTIFY_PROVIDERS = ["feishu", "dingtalk", "wecom", "telegram", "generic_json"];
const notifyPanelState = { open: false, item: null, error: "", done: "", busy: false, provider: "feishu" };

/** The whole body of the window for a state; pure, so the tests can read it without a browser. */
function notifyPanelHtml(s) {
  const error = githubNoticeHtml(s.error);
  if (!s.item) return error || `<div class="muted">${esc(t("integrations.loading"))}</div>`;
  const st = s.item.status || {};
  const off = s.item.enabled === false ? githubNoticeHtml(t("integrations.offNote"), "warn") : "";
  const disabled = s.busy ? " disabled" : "";
  const facts = `<ul class="github-facts"><li>${esc(t("notify.factWhen"))}</li><li>${esc(t("notify.factWhat"))}</li></ul>`;
  if (st.state === "connected" || st.state === "error") {
    return `${error}${off}${st.state === "error" ? githubNoticeHtml(integrationReasonText(s.item)) : ""}
      ${s.done ? githubNoticeHtml(s.done, "ok") : ""}
      <p class="github-lead">${esc(t("notify.ready", { provider: t(`notify.provider.${st.provider}`) }))}</p>
      ${facts}
      <div class="action-row github-actions">
        <button type="button" class="btn btn-secondary btn-sm" data-notify-action="test"${disabled}>${esc(t("notify.testBtn"))}</button>
        <button type="button" class="btn btn-danger btn-sm" data-notify-action="remove"${disabled}>${esc(t("notify.removeBtn"))}</button>
      </div>`;
  }
  const signed = s.provider === "feishu" || s.provider === "dingtalk";
  return `${error}${off}
    <p class="github-lead">${esc(t("notify.lead"))}</p>
    <form id="notify-form">
      <div class="form-group"><label class="form-label" for="notify-provider">${esc(t("notify.providerLabel"))}</label>
        <select id="notify-provider" class="select" name="provider"${disabled}>${NOTIFY_PROVIDERS.map((id) =>
          `<option value="${id}"${id === s.provider ? " selected" : ""}>${esc(t(`notify.provider.${id}`))}</option>`).join("")}</select></div>
      <div class="form-group"><label class="form-label" for="notify-url">${esc(t("notify.urlLabel"))}</label>
        <input id="notify-url" class="input" name="url" type="password" autocomplete="off" required${disabled} />
        <div class="muted text-xs" style="margin-top:4px">${esc(t(`notify.hint.${s.provider}`))}</div></div>
      ${signed ? `<div class="form-group"><label class="form-label" for="notify-secret">${esc(t("notify.secretLabel"))}</label>
        <input id="notify-secret" class="input" name="secret" type="password" autocomplete="off"${disabled} /></div>` : ""}
      ${facts}
      <div class="action-row github-actions"><button type="submit" class="btn btn-primary btn-sm"${disabled}>${esc(t("notify.saveBtn"))}</button></div>
    </form>`;
}

function renderNotifyPanel() {
  if (!notifyPanelState.open) return;
  const modal = document.getElementById("notify-modal");
  modal.querySelector("#notify-modal-title").textContent = t("integration.phone_notify.name");
  modal.querySelector("#btn-close-notify").setAttribute("aria-label", t("files.closeAria"));
  modal.querySelector("#notify-modal-body").innerHTML = notifyPanelHtml(notifyPanelState);
}

/** The Integrations page under this window lists the same integrations: keep it true. */
function notifyApplyList(list) {
  notifyPanelState.item = list.find((item) => item.id === "phone_notify") || null;
  integrationsState.list = list;
  renderIntegrationsPage();
  renderNotifyPanel();
}

async function notifyPanelAction(action, body = {}) {
  const s = notifyPanelState;
  if (s.busy || (action === "remove" && !confirm(t("notify.removeConfirm")))) return;
  Object.assign(s, { busy: true, error: "", done: "" });
  // The form keeps what was typed until the service answered: only its controls are locked.
  const controls = document.querySelectorAll("#notify-modal-body input, #notify-modal-body select, #notify-modal-body button");
  controls.forEach((el) => { el.disabled = true; });
  let list = null;
  try {
    list = (await apiFetch(`/api/live/integrations/phone_notify/${action}`, { method: "POST", body: JSON.stringify(body) })).integrations || [];
    if (action !== "remove") s.done = t("notify.testSent");
  } catch (err) {
    s.error = t(action === "remove" ? "notify.removeFailed" : "notify.notTaken", { reason: String(err?.message || err) });
  }
  s.busy = false;
  if (list) return notifyApplyList(list);
  if (action === "save") {
    controls.forEach((el) => { el.disabled = false; });
    const old = document.querySelector("#notify-modal-body > .github-notice-danger");
    if (old) old.remove();
    document.getElementById("notify-modal-body").insertAdjacentHTML("afterbegin", githubNoticeHtml(s.error));
    return undefined;
  }
  return refreshNotifyPanel();
}

async function refreshNotifyPanel() {
  try {
    notifyApplyList((await apiFetch("/api/live/integrations", { cache: "no-store" })).integrations || []);
  } catch (err) {
    notifyPanelState.error = t("integrations.loadFailed", { reason: String(err?.message || err) });
    notifyPanelState.item = null;
    renderNotifyPanel();
  }
}

function openNotifyPanel() {
  const modal = document.getElementById("notify-modal");
  if (!modal.dataset.bound) {
    modal.dataset.bound = "true";
    modal.addEventListener("click", (e) => {
      const action = e.target.closest("[data-notify-action]");
      if (e.target === modal || e.target.closest("#btn-close-notify")) closeNotifyPanel();
      else if (action) notifyPanelAction(action.dataset.notifyAction);
    });
    modal.addEventListener("change", (e) => {
      if (e.target.id !== "notify-provider") return;
      const url = document.getElementById("notify-url").value;
      notifyPanelState.provider = e.target.value;
      notifyPanelState.error = "";
      renderNotifyPanel();
      document.getElementById("notify-url").value = url;
    });
    modal.addEventListener("submit", (e) => {
      e.preventDefault();
      notifyPanelAction("save", Object.fromEntries(new FormData(e.target)));
    });
  }
  Object.assign(notifyPanelState, { open: true, item: null, error: "", done: "" });
  document.body.appendChild(modal); // above the Integrations page it was opened from
  modal.classList.remove("hidden");
  renderNotifyPanel();
  return refreshNotifyPanel();
}

function closeNotifyPanel() {
  notifyPanelState.open = false;
  document.getElementById("notify-modal-body").innerHTML = ""; // a typed address does not stay in the page
  document.getElementById("notify-modal").classList.add("hidden");
}

if (typeof registerIntegrationPanel === "function") registerIntegrationPanel("phone_notify", openNotifyPanel);
