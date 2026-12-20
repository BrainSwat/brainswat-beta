/* Topology Studio · Office document preview (F64): install LibreOffice on the Broker's machine, see how far it is,
 * remove it. Opens from its card on the Integrations page and shows only what /api/live/integrations answered.
 * Classic script sharing the global scope; loaded after integrations.js and before bootstrap.js. */

const officePanelState = { open: false, item: null, error: "", busy: false, pollTimer: null };

/** The whole body of the window for a state; pure, so the tests can read it without a browser. */
function officePanelHtml(s) {
  const error = githubNoticeHtml(s.error);
  if (!s.item) return error || `<div class="muted">${esc(t("integrations.loading"))}</div>`;
  const st = s.item.status || {};
  const install = st.install || {};
  const off = s.item.enabled === false;
  const disabled = s.busy ? " disabled" : "";
  const button = (action, label, tone) => `<button type="button" class="btn ${tone} btn-sm" data-office-action="${action}"${disabled}>${esc(label)}</button>`;
  if (st.state === "connecting") {
    const percent = install.step === "download" && install.percent !== null ? ` ${install.percent}%` : "";
    return `${error}
      <div class="github-wait" role="status"><span class="github-wait-dot" aria-hidden="true"></span><span>${esc(t(`office.step.${install.step || "check"}`))}${esc(percent)}</span></div>
      <p class="muted github-small">${esc(t("office.installHint"))}</p>
      <div class="action-row github-actions">${button("cancel", t("office.cancelBtn"), "btn-secondary")}</div>`;
  }
  if (st.state === "connected") {
    return `${error}${off ? githubNoticeHtml(t("integrations.offNote"), "warn") : ""}
      <p class="github-lead">${esc(install.own_copy ? t("office.readyOwn", { version: install.version }) : t("office.readySystem"))}</p>
      ${install.chinese_font === false ? githubNoticeHtml(t("office.noChineseFont"), "warn") : ""}
      <ul class="github-facts"><li>${esc(t("office.factLocal"))}</li><li>${esc(t(install.no_network ? "office.factNoNetwork" : "office.factNoLinks"))}</li></ul>
      <div class="action-row github-actions">${button("remove", t(install.own_copy ? "office.removeBtn" : "office.forgetBtn"), "btn-danger")}</div>`;
  }
  const size = install.download_bytes ? fileSizeText(install.download_bytes) : "";
  return `${error}${off ? githubNoticeHtml(t("integrations.offNote"), "warn") : ""}
    ${st.reason ? githubNoticeHtml(integrationReasonText(s.item)) : ""}
    <p class="github-lead">${esc(t("office.lead"))}</p>
    <ul class="github-facts">
      <li>${esc(size ? t("office.factDownload", { size }) : t("office.factFind"))}</li>
      ${size ? `<li>${esc(t("office.factFolder", { folder: install.folder }))}</li>` : ""}
      <li>${esc(t("office.factLocal"))}</li>
    </ul>
    <div class="action-row github-actions">${off ? "" : button("install", t(size ? (st.reason ? "office.installAgainBtn" : "office.installBtn") : "office.findBtn"), "btn-primary")}</div>`;
}

function renderOfficePanel() {
  const s = officePanelState;
  clearTimeout(s.pollTimer);
  s.pollTimer = null;
  if (!s.open) return;
  const modal = document.getElementById("office-modal");
  modal.querySelector("#office-modal-title").textContent = t("office.title");
  modal.querySelector("#btn-close-office").setAttribute("aria-label", t("files.closeAria"));
  modal.querySelector("#office-modal-body").innerHTML = officePanelHtml(s);
  if (s.item?.status?.state === "connecting") s.pollTimer = setTimeout(refreshOfficePanel, 1500);
}

/** The Integrations page under this window lists the same integrations: keep it true. */
function officeApplyList(list) {
  officePanelState.item = list.find((item) => item.id === "libreoffice") || null;
  integrationsState.list = list;
  renderIntegrationsPage();
  renderOfficePanel();
}

async function refreshOfficePanel() {
  const s = officePanelState;
  try {
    const answer = await apiFetch("/api/live/integrations", { cache: "no-store" });
    officeApplyList(answer.integrations || []);
  } catch (err) {
    s.error = t("integrations.loadFailed", { reason: String(err?.message || err) });
    const waiting = s.item?.status?.state === "connecting";
    if (!waiting) s.item = null;
    renderOfficePanel();
  }
}

async function officePanelAction(action) {
  const s = officePanelState;
  if (action === "remove" && !confirm(t("office.removeConfirm"))) return;
  s.busy = true;
  s.error = "";
  renderOfficePanel();
  let list = null;
  try {
    list = (await apiFetch(`/api/live/integrations/libreoffice/${action}`, { method: "POST", body: "{}" })).integrations || [];
  } catch (err) {
    s.error = t("office.actionFailed", { reason: String(err?.message || err) });
  }
  s.busy = false;
  if (list) officeApplyList(list);
  else renderOfficePanel();
}

function openOfficePanel() {
  const s = officePanelState;
  const modal = document.getElementById("office-modal");
  if (!modal.dataset.bound) {
    modal.dataset.bound = "true";
    modal.addEventListener("click", (e) => {
      const action = e.target.closest("[data-office-action]");
      if (e.target === modal || e.target.closest("#btn-close-office")) closeOfficePanel();
      else if (action) officePanelAction(action.dataset.officeAction);
    });
  }
  Object.assign(s, { open: true, item: null, error: "" });
  document.body.appendChild(modal); // above the Integrations page it was opened from
  modal.classList.remove("hidden");
  renderOfficePanel();
  return refreshOfficePanel();
}

function closeOfficePanel() {
  officePanelState.open = false;
  renderOfficePanel();
  document.getElementById("office-modal").classList.add("hidden");
}

if (typeof registerIntegrationPanel === "function") registerIntegrationPanel("libreoffice", openOfficePanel);
