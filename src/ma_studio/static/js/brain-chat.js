/* Topology Studio · Brain conversation panel (F24). Classic script sharing the global scope; load order is set in index.html. */

const BRAIN_CHAT_POLL_MS = 4000;

const brainChatState = {
  open: false,
  brainId: null,
  brainName: "",
  projectId: null,
  runId: null,
  runTitle: "",
  messages: [],
  loading: false,
  sending: false,
  error: "",
  pollTimer: null,
  bound: false,
  reqSeq: 0,
};

function getLiveBrainRecord(brainId) {
  if (!brainId) return null;
  return (appState.live.brains || []).find((b) => b.brain_id === brainId) || null;
}

function isBrainChatOnline(brainId) {
  if (!appState.live.connected || !brainId) return false;
  const rec = getLiveBrainRecord(brainId);
  return Boolean(rec && rec.online && !rec.revoked_at);
}

function formatBrainMessageTime(isoStr) {
  if (!isoStr) return "";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return String(isoStr);
  const pad = (n) => String(n).padStart(2, "0");
  const hhmmss = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  const now = new Date();
  const isToday =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (isToday) return hhmmss;
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${hhmmss}`;
}

function bindBrainChatEvents() {
  if (brainChatState.bound) return;
  brainChatState.bound = true;

  document.getElementById("btn-close-brain-chat")?.addEventListener("click", closeBrainChat);
  document.getElementById("btn-brain-chat-refresh")?.addEventListener("click", () => {
    fetchBrainChatMessages({ incremental: false, forceScroll: false });
  });
  document.getElementById("btn-brain-chat-send")?.addEventListener("click", sendBrainChatMessage);

  const inputEl = document.getElementById("brain-chat-input");
  if (inputEl) {
    inputEl.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendBrainChatMessage();
      }
    });
  }

  const modalEl = document.getElementById("brain-chat-modal");
  if (modalEl) {
    modalEl.addEventListener("mousedown", (e) => {
      if (e.target === modalEl) closeBrainChat();
    });
  }

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && brainChatState.open) {
      closeBrainChat();
    }
  });
}

function updateBrainChatPresenceUi() {
  const pillEl = document.getElementById("brain-chat-status-pill");
  const offlineBanner = document.getElementById("brain-chat-offline-banner");
  const brainId = brainChatState.brainId;
  const rec = getLiveBrainRecord(brainId);
  const online = isBrainChatOnline(brainId);

  if (pillEl) {
    pillEl.className = "pill";
    if (!appState.live.connected) {
      pillEl.classList.add("pill-brain-disconnected");
      pillEl.textContent = t("brainChat.statusDisconnected");
    } else if (rec?.revoked_at) {
      pillEl.classList.add("pill-brain-disconnected");
      pillEl.textContent = t("brainChat.statusRevoked");
    } else if (online) {
      pillEl.classList.add("pill-brain-ready");
      pillEl.textContent = t("brainChat.statusOnline");
    } else if (rec) {
      pillEl.classList.add("pill-brain-disconnected");
      pillEl.textContent = t("brainChat.statusPresence", { label: brainPresenceLabel(rec) });
    } else {
      pillEl.classList.add("pill-brain-disconnected");
      pillEl.textContent = t("brainChat.statusInactive");
    }
  }

  if (offlineBanner) {
    offlineBanner.classList.toggle("hidden", online);
  }
}

function setBrainChatError(message) {
  brainChatState.error = message || "";
  const errEl = document.getElementById("brain-chat-error");
  if (!errEl) return;
  if (brainChatState.error) {
    errEl.textContent = brainChatState.error;
    errEl.classList.remove("hidden");
  } else {
    errEl.textContent = "";
    errEl.classList.add("hidden");
  }
}

function renderBrainChatMessages({ forceScroll = false } = {}) {
  const listEl = document.getElementById("brain-chat-messages");
  if (!listEl) return;

  const wasAtBottom =
    forceScroll || listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight < 48;

  if (brainChatState.loading && brainChatState.messages.length === 0) {
    listEl.innerHTML = `<div class="brain-chat-empty">${esc(t("brainChat.loading"))}</div>`;
    return;
  }

  if (brainChatState.messages.length === 0) {
    listEl.innerHTML = `<div class="brain-chat-empty">${t("brainChat.empty")}</div>`;
    return;
  }

  listEl.innerHTML = brainChatState.messages
    .map((m) => {
      const fromBrain = m.direction === "from_brain";
      const cls = fromBrain ? "brain-chat-msg-brain" : "brain-chat-msg-operator";
      const msgBrainId = m.brain_id || brainChatState.brainId || "";
      const brainIcon = fromBrain && typeof agentIconForAgent === "function" ? agentIconForAgent(msgBrainId) : "";
      const dirLabel = fromBrain
        ? esc(t("brainChat.dirBrain", { id: msgBrainId }))
        : esc(t("brainChat.dirOperator"));
      const ts = formatBrainMessageTime(m.created_at);
      const runBadge = m.run_id ? `<span class="pill">${esc(t("brainChat.runBadge", { id: m.run_id }))}</span>` : "";
      return `
        <div class="brain-chat-msg ${cls}" data-message-id="${esc(m.message_id || "")}">
          <div class="brain-chat-msg-head">
            <span><strong>${brainIcon}${dirLabel}</strong> ${runBadge}</span>
            <span title="${esc(m.created_at || "")}">${esc(ts)}</span>
          </div>
          <div class="brain-chat-msg-body">${esc(m.text || "")}</div>
        </div>
      `;
    })
    .join("");

  if (wasAtBottom) {
    listEl.scrollTop = listEl.scrollHeight;
  }
}

function mergeBrainChatMessages(incoming) {
  if (!Array.isArray(incoming) || incoming.length === 0) return false;
  const seen = new Set(brainChatState.messages.map((m) => m.message_id));
  let added = false;
  for (const msg of incoming) {
    if (!msg || (msg.message_id && seen.has(msg.message_id))) continue;
    if (msg.message_id) seen.add(msg.message_id);
    brainChatState.messages.push(msg);
    added = true;
  }
  return added;
}

async function refreshBrainListForChat() {
  try {
    const res = await apiFetch("/api/live/brains");
    if (Array.isArray(res?.brains)) {
      appState.live.brains = res.brains;
    }
  } catch {
    /* keep existing state */
  }
  if (brainChatState.open) {
    updateBrainChatPresenceUi();
  }
}

async function fetchBrainChatMessages({ incremental = false, forceScroll = false, silent = false } = {}) {
  if (!brainChatState.open || !brainChatState.brainId) return;
  const brainId = brainChatState.brainId;
  const projectId = brainChatState.projectId;
  const seq = ++brainChatState.reqSeq;

  if (!incremental && brainChatState.messages.length === 0) {
    brainChatState.loading = true;
    renderBrainChatMessages();
  }

  try {
    const q = new URLSearchParams();
    if (projectId) q.set("project_id", projectId);
    q.set("limit", "200");
    const lastId =
      incremental && brainChatState.messages.length > 0
        ? brainChatState.messages[brainChatState.messages.length - 1]?.message_id
        : null;
    if (lastId) q.set("after", lastId);

    const data = await apiFetch(`/api/live/brains/${encodeURIComponent(brainId)}/messages?${q.toString()}`);
    if (!brainChatState.open || seq !== brainChatState.reqSeq || brainChatState.brainId !== brainId) return;

    brainChatState.loading = false;
    const msgs = Array.isArray(data?.messages) ? data.messages : [];
    if (incremental && lastId) {
      if (mergeBrainChatMessages(msgs)) {
        renderBrainChatMessages({ forceScroll });
      }
    } else {
      brainChatState.messages = msgs;
      renderBrainChatMessages({ forceScroll });
    }
    if (!silent) setBrainChatError("");
  } catch (err) {
    if (!brainChatState.open || seq !== brainChatState.reqSeq) return;
    brainChatState.loading = false;
    setBrainChatError(err.message);
    renderBrainChatMessages();
  }
}

async function sendBrainChatMessage() {
  if (!brainChatState.open || brainChatState.sending) return;
  const inputEl = document.getElementById("brain-chat-input");
  const sendBtn = document.getElementById("btn-brain-chat-send");
  if (!inputEl) return;

  const text = inputEl.value.trim();
  if (!text) {
    inputEl.focus();
    return;
  }
  if (!brainChatState.projectId) {
    setBrainChatError(t("brainChat.errNoProject"));
    return;
  }

  brainChatState.sending = true;
  if (sendBtn) sendBtn.disabled = true;
  setBrainChatError("");

  try {
    const body = {
      project_id: brainChatState.projectId,
      text,
      run_id: brainChatState.runId || null,
    };
    const msg = await apiFetch(`/api/live/brains/${encodeURIComponent(brainChatState.brainId)}/messages`, {
      method: "POST",
      body: JSON.stringify(body),
    });
    inputEl.value = "";
    if (msg && typeof msg === "object") {
      mergeBrainChatMessages([msg]);
      renderBrainChatMessages({ forceScroll: true });
    }
    updateBrainChatPresenceUi();
    if (typeof refreshLiveSnapshot === "function") {
      refreshLiveSnapshot({ silent: true });
    }
  } catch (err) {
    setBrainChatError(err.message);
  } finally {
    brainChatState.sending = false;
    if (sendBtn) sendBtn.disabled = false;
    inputEl.focus();
  }
}

function refreshBrainChatHeader() {
  const titleEl = document.getElementById("brain-chat-title");
  const subEl = document.getElementById("brain-chat-subtitle");
  if (titleEl && brainChatState.brainName) {
    const titleText = t("brainChat.titleWithName", { name: brainChatState.brainName });
    const brainIcon = typeof agentIconForAgent === "function" ? agentIconForAgent(brainChatState.brainId) : "";
    if (brainIcon) {
      titleEl.innerHTML = `${brainIcon}${esc(titleText)}`;
    } else {
      titleEl.textContent = titleText;
    }
  }
  if (subEl && brainChatState.brainId) {
    const parts = [t("brainChat.subBrainId", { id: brainChatState.brainId })];
    if (brainChatState.projectId) parts.push(t("brainChat.subProject", { id: brainChatState.projectId }));
    if (brainChatState.runId) {
      parts.push(
        brainChatState.runTitle
          ? t("brainChat.subRunWithTitle", { id: brainChatState.runId, title: brainChatState.runTitle })
          : t("brainChat.subRun", { id: brainChatState.runId })
      );
    }
    subEl.textContent = parts.join(" · ");
  }
}

function openBrainChat({ brainId, brainName = "", projectId = null, runId = null, runTitle = "" } = {}) {
  bindBrainChatEvents();
  const resolvedProjectId = projectId || appState.live.projectId || getCanvasLiveProjectId(getActiveCanvas()) || "";
  if (!brainId) {
    showToast(t("brainChat.toastNoBrain"), "warn");
    return;
  }

  clearInterval(brainChatState.pollTimer);
  brainChatState.open = true;
  brainChatState.brainId = brainId;
  brainChatState.brainName = brainName || brainId;
  brainChatState.projectId = resolvedProjectId;
  brainChatState.runId = runId || null;
  brainChatState.runTitle = runTitle || "";
  brainChatState.messages = [];
  brainChatState.loading = true;
  brainChatState.sending = false;
  setBrainChatError("");

  refreshBrainChatHeader();

  updateBrainChatPresenceUi();
  renderBrainChatMessages({ forceScroll: true });

  const modalEl = document.getElementById("brain-chat-modal");
  if (modalEl) modalEl.classList.remove("hidden");

  refreshBrainListForChat();
  fetchBrainChatMessages({ incremental: false, forceScroll: true });

  brainChatState.pollTimer = setInterval(() => {
    if (!brainChatState.open) return;
    refreshBrainListForChat();
    fetchBrainChatMessages({ incremental: true, silent: true });
  }, BRAIN_CHAT_POLL_MS);

  setTimeout(() => document.getElementById("brain-chat-input")?.focus(), 40);
}

function closeBrainChat() {
  brainChatState.open = false;
  clearInterval(brainChatState.pollTimer);
  brainChatState.pollTimer = null;
  document.getElementById("brain-chat-modal")?.classList.add("hidden");
}

function handleLiveBrainMessageEvent(rawEventData) {
  if (!brainChatState.open) return;
  let evt = null;
  try {
    evt = typeof rawEventData === "string" ? JSON.parse(rawEventData) : rawEventData;
  } catch {
    evt = null;
  }
  const evtBrainId = evt?.actor_id || evt?.payload?.target_brain_id || null;
  if (evtBrainId && evtBrainId !== brainChatState.brainId) return;
  refreshBrainListForChat();
  fetchBrainChatMessages({ incremental: true, silent: true });
}
