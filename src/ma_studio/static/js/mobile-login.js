/* Topology Studio · Mobile QR login modal. Classic script sharing the global scope; load order is set in index.html. */

const MOBILE_LOGIN_POLL_MS = 2000;
const MOBILE_LOGIN_TICK_MS = 1000;

const mobileLoginState = {
  open: false,
  phase: "idle", // "idle" | "loading" | "ready" | "used" | "expired" | "local_mode" | "error"
  codeId: null,
  url: null,
  expiresAt: 0,
  ttlSec: 300,
  baseIsLoopback: false,
  errorMessage: "",
  qrSvg: "",
  requestSeq: 0,
  pollTimer: null,
  countdownTimer: null,
};

function formatMobileLoginCountdown(remainingSec) {
  const clamped = Math.max(0, Math.floor(Number(remainingSec) || 0));
  const mins = Math.floor(clamped / 60);
  const secs = clamped % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function getMobileLoginRemainingSec() {
  if (!mobileLoginState.expiresAt) return 0;
  return Math.max(0, Math.ceil(mobileLoginState.expiresAt - Date.now() / 1000));
}

function buildMobileLoginQrSvg(url) {
  if (typeof qrcode !== "function") {
    throw new Error("QR encoder not loaded");
  }
  const qr = qrcode(0, "M");
  qr.addData(String(url));
  qr.make();
  return qr.createSvgTag({
    cellSize: 4,
    margin: 16,
    scalable: true,
    alt: t("mobileLogin.qrAlt"),
  });
}

function stopMobileLoginTimers() {
  if (mobileLoginState.pollTimer !== null) {
    clearInterval(mobileLoginState.pollTimer);
    mobileLoginState.pollTimer = null;
  }
  if (mobileLoginState.countdownTimer !== null) {
    clearInterval(mobileLoginState.countdownTimer);
    mobileLoginState.countdownTimer = null;
  }
}

function startMobileLoginTimers(seq) {
  stopMobileLoginTimers();
  mobileLoginState.countdownTimer = setInterval(() => {
    tickMobileLoginCountdown(seq);
  }, MOBILE_LOGIN_TICK_MS);
  mobileLoginState.pollTimer = setInterval(() => pollMobileLoginStatus(seq), MOBILE_LOGIN_POLL_MS);
}

function tickMobileLoginCountdown(seq) {
  if (!mobileLoginState.open || seq !== mobileLoginState.requestSeq || mobileLoginState.phase !== "ready") {
    stopMobileLoginTimers();
    return;
  }
  const remaining = getMobileLoginRemainingSec();
  if (remaining <= 0) {
    mobileLoginState.phase = "expired";
    mobileLoginState.url = null;
    stopMobileLoginTimers();
    renderMobileLoginModal();
    return;
  }
  const el = document.getElementById("mobile-login-countdown");
  if (el) {
    el.textContent = t("mobileLogin.countdown", { time: formatMobileLoginCountdown(remaining) });
  }
}

async function pollMobileLoginStatus(seq) {
  if (
    !mobileLoginState.open
    || seq !== mobileLoginState.requestSeq
    || mobileLoginState.phase !== "ready"
    || !mobileLoginState.codeId
  ) {
    stopMobileLoginTimers();
    return;
  }
  const codeId = mobileLoginState.codeId;
  try {
    const res = await fetch(`/api/live/mobile-login/${encodeURIComponent(codeId)}`, {
      cache: "no-store",
      headers: studioHeaders(),
    });
    if (!mobileLoginState.open || seq !== mobileLoginState.requestSeq || mobileLoginState.phase !== "ready") {
      return;
    }
    if (!res.ok) return;
    const payload = await res.json();
    if (!mobileLoginState.open || seq !== mobileLoginState.requestSeq || mobileLoginState.phase !== "ready") {
      return;
    }
    const status = payload?.status;
    if (status === "used") {
      mobileLoginState.phase = "used";
      mobileLoginState.url = null;
      stopMobileLoginTimers();
      renderMobileLoginModal();
    } else if (status === "expired" || status === "unknown") {
      mobileLoginState.phase = "expired";
      mobileLoginState.url = null;
      stopMobileLoginTimers();
      renderMobileLoginModal();
    }
  } catch {
    /* keep polling until valid response or expiry */
  }
}

async function mintMobileLoginCode() {
  stopMobileLoginTimers();
  mobileLoginState.requestSeq += 1;
  const seq = mobileLoginState.requestSeq;
  mobileLoginState.phase = "loading";
  mobileLoginState.codeId = null;
  mobileLoginState.url = null;
  mobileLoginState.expiresAt = 0;
  mobileLoginState.baseIsLoopback = false;
  mobileLoginState.errorMessage = "";
  mobileLoginState.qrSvg = "";
  renderMobileLoginModal();

  try {
    const res = await fetch("/api/live/mobile-login", {
      method: "POST",
      cache: "no-store",
      headers: studioHeaders({ "Content-Type": "application/json" }),
    });
    let payload = null;
    try {
      payload = await res.json();
    } catch {
      payload = null;
    }
    if (!mobileLoginState.open || seq !== mobileLoginState.requestSeq) return;

    if (res.status === 409 && payload?.reason === "local_mode") {
      mobileLoginState.phase = "local_mode";
      renderMobileLoginModal();
      return;
    }

    if (!res.ok || !payload?.ok || !payload?.url || !payload?.code_id) {
      mobileLoginState.phase = "error";
      mobileLoginState.errorMessage =
        payload?.error
        || (typeof payload?.detail === "string" ? payload.detail : payload?.detail?.message)
        || `HTTP ${res.status}`;
      renderMobileLoginModal();
      return;
    }

    mobileLoginState.codeId = String(payload.code_id);
    mobileLoginState.url = String(payload.url);
    mobileLoginState.ttlSec = Number(payload.ttl_sec) || 300;
    mobileLoginState.expiresAt = Number(payload.expires_at) || (Date.now() / 1000 + mobileLoginState.ttlSec);
    mobileLoginState.baseIsLoopback = Boolean(payload.base_is_loopback);
    mobileLoginState.qrSvg = buildMobileLoginQrSvg(mobileLoginState.url);
    mobileLoginState.phase = "ready";
    renderMobileLoginModal();
    startMobileLoginTimers(seq);
  } catch (err) {
    if (!mobileLoginState.open || seq !== mobileLoginState.requestSeq) return;
    mobileLoginState.phase = "error";
    mobileLoginState.errorMessage = err?.message || String(err);
    renderMobileLoginModal();
  }
}

async function copyMobileLoginLink() {
  if (mobileLoginState.phase !== "ready" || !mobileLoginState.url) return;
  const text = mobileLoginState.url;
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text);
    } else if (typeof document !== "undefined" && typeof document.createElement === "function") {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = typeof document.execCommand === "function" && document.execCommand("copy");
      ta.remove();
      if (!ok) throw new Error("copy failed");
    } else {
      throw new Error("clipboard unavailable");
    }
    if (typeof showToast === "function") showToast(t("mobileLogin.copied"), "success");
  } catch {
    if (typeof showToast === "function") showToast(t("mobileLogin.copyFailed"), "error");
  }
}

function renderMobileLoginModal() {
  const body = document.getElementById("mobile-login-body");
  const copyBtn = document.getElementById("btn-mobile-login-copy");
  const regenBtn = document.getElementById("btn-mobile-login-regen");
  if (!body) return;

  const phase = mobileLoginState.phase;
  copyBtn?.classList.toggle("hidden", phase !== "ready" || !mobileLoginState.url);
  regenBtn?.classList.toggle("hidden", !(phase === "ready" || phase === "expired" || phase === "used" || phase === "error"));

  if (phase === "loading") {
    body.innerHTML = `<div class="mobile-login-loading">${esc(t("mobileLogin.loading"))}</div>`;
    return;
  }

  if (phase === "local_mode") {
    body.innerHTML = `
      <div class="mobile-login-status-card is-warn" role="status">
        <div class="mobile-login-status-title">${esc(t("mobileLogin.localModeTitle"))}</div>
        <div>${esc(t("mobileLogin.localModeDesc"))}</div>
        <code class="mobile-login-cmd">ma serve --network-mode tailscale</code>
      </div>
    `;
    return;
  }

  if (phase === "error") {
    body.innerHTML = `
      <div class="mobile-login-status-card is-error" role="alert">
        <div class="mobile-login-status-title">${esc(t("mobileLogin.errorTitle"))}</div>
        <div>${esc(mobileLoginState.errorMessage)}</div>
      </div>
    `;
    return;
  }

  if (phase === "used") {
    body.innerHTML = `
      <div class="mobile-login-status-card is-ok" role="status">
        <div class="mobile-login-status-title">✓ ${esc(t("mobileLogin.usedTitle"))}</div>
        <div>${esc(t("mobileLogin.usedDesc"))}</div>
      </div>
    `;
    return;
  }

  if (phase === "expired") {
    body.innerHTML = `
      <div class="mobile-login-qr-wrap is-expired">
        <div class="mobile-login-qr-svg" aria-hidden="true">${mobileLoginState.qrSvg}</div>
        <div class="mobile-login-qr-overlay" role="status">
          <div class="mobile-login-expired-badge">${esc(t("mobileLogin.expired"))}</div>
          <button type="button" class="btn btn-primary btn-sm" data-mobile-login-regen="1">${esc(t("mobileLogin.regenerate"))}</button>
        </div>
      </div>
      <p class="mobile-login-hint">${esc(t("mobileLogin.expiredDesc"))}</p>
    `;
    return;
  }

  if (phase === "ready") {
    const remaining = getMobileLoginRemainingSec();
    const loopbackHtml = mobileLoginState.baseIsLoopback
      ? `
        <div class="mobile-login-banner" role="alert">
          <div class="mobile-login-banner-title">${esc(t("mobileLogin.loopbackWarnTitle"))}</div>
          <div>${esc(t("mobileLogin.loopbackWarnDesc"))}</div>
          <code class="mobile-login-cmd">--public-url http://&lt;tailscale-or-LAN-address&gt;:&lt;port&gt;</code>
        </div>
      `
      : "";
    body.innerHTML = `
      ${loopbackHtml}
      <div class="mobile-login-qr-wrap">
        <div class="mobile-login-qr-svg">${mobileLoginState.qrSvg}</div>
      </div>
      <div id="mobile-login-countdown" class="mobile-login-countdown">${esc(t("mobileLogin.countdown", { time: formatMobileLoginCountdown(remaining) }))}</div>
      <p class="mobile-login-hint">${esc(t("mobileLogin.hint"))}</p>
    `;
    return;
  }

  body.innerHTML = "";
}

function openMobileLoginModal() {
  const modal = document.getElementById("mobile-login-modal");
  if (!modal) return;
  mobileLoginState.open = true;
  modal.classList.remove("hidden");
  return mintMobileLoginCode();
}

function closeMobileLoginModal() {
  mobileLoginState.open = false;
  mobileLoginState.requestSeq += 1;
  mobileLoginState.url = null;
  stopMobileLoginTimers();
  document.getElementById("mobile-login-modal")?.classList.add("hidden");
}

function bindMobileLoginEvents() {
  const openBtn = document.getElementById("btn-mobile-login");
  if (openBtn && !openBtn.dataset?.mobileLoginBound) {
    if (openBtn.dataset) openBtn.dataset.mobileLoginBound = "1";
    openBtn.addEventListener("click", openMobileLoginModal);
  }
  const closeBtn = document.getElementById("btn-close-mobile-login");
  if (closeBtn && !closeBtn.dataset?.mobileLoginBound) {
    if (closeBtn.dataset) closeBtn.dataset.mobileLoginBound = "1";
    closeBtn.addEventListener("click", closeMobileLoginModal);
  }
  const doneBtn = document.getElementById("btn-done-mobile-login");
  if (doneBtn && !doneBtn.dataset?.mobileLoginBound) {
    if (doneBtn.dataset) doneBtn.dataset.mobileLoginBound = "1";
    doneBtn.addEventListener("click", closeMobileLoginModal);
  }
  const modal = document.getElementById("mobile-login-modal");
  if (modal && !modal.dataset?.mobileLoginBound) {
    if (modal.dataset) modal.dataset.mobileLoginBound = "1";
    modal.addEventListener("click", (e) => {
      if (e.target.id === "mobile-login-modal") closeMobileLoginModal();
    });
  }
  const regenBtn = document.getElementById("btn-mobile-login-regen");
  if (regenBtn && !regenBtn.dataset?.mobileLoginBound) {
    if (regenBtn.dataset) regenBtn.dataset.mobileLoginBound = "1";
    regenBtn.addEventListener("click", mintMobileLoginCode);
  }
  const copyBtn = document.getElementById("btn-mobile-login-copy");
  if (copyBtn && !copyBtn.dataset?.mobileLoginBound) {
    if (copyBtn.dataset) copyBtn.dataset.mobileLoginBound = "1";
    copyBtn.addEventListener("click", copyMobileLoginLink);
  }
  const body = document.getElementById("mobile-login-body");
  if (body && !body.dataset?.mobileLoginBound) {
    if (body.dataset) body.dataset.mobileLoginBound = "1";
    body.addEventListener("click", (e) => {
      if (e.target?.closest?.("[data-mobile-login-regen]")) {
        mintMobileLoginCode();
      }
    });
  }
  if (typeof document !== "undefined" && !document._mobileLoginEscBound) {
    document._mobileLoginEscBound = true;
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && mobileLoginState.open) {
        closeMobileLoginModal();
      }
    });
  }
}
