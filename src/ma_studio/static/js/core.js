/* Topology Studio · Constants, app state, API helpers and data accessors. Classic script sharing the global scope; load order is set in index.html. */

const PERMISSION_OPTIONS = [
  { value: "peer", get label() { return t("perm.peer"); } },
  { value: "delegate", get label() { return t("perm.delegate"); } },
  { value: "review-only", get label() { return t("perm.review-only"); } },
  { value: "worktree-rw", get label() { return t("perm.worktree-rw"); } },
  { value: "read-write", get label() { return t("perm.read-write"); } },
  { value: "read-only", get label() { return t("perm.read-only"); } },
  { value: "exec", get label() { return t("perm.exec"); } },
  { value: "inspect-only", get label() { return t("perm.inspect-only"); } },
  { value: "hosted-on", get label() { return t("perm.hosted-on"); } },
  { value: "network-reachable", get label() { return t("perm.network-reachable"); } },
];

const PROVIDER_OPTIONS = [
  "claude_code", "codex", "agy", "dsh", "cursor", "aider", "openhands", "openai_api", "generic_mcp", "acp", "custom_cli", "mock",
];
const EFFORT_OPTIONS = [
  { value: "", get label() { return t("effort.default"); } },
  { value: "low", get label() { return t("effort.low"); } },
  { value: "medium", get label() { return t("effort.medium"); } },
  { value: "high", get label() { return t("effort.high"); } },
  { value: "xhigh", get label() { return t("effort.xhigh"); } },
  { value: "max", get label() { return t("effort.max"); } },
  { value: "ultra", get label() { return t("effort.ultra"); } },
];
const EFFORTS_BY_PROVIDER = {
  claude_code: ["low", "medium", "high", "xhigh", "max"],
  agy: ["low", "medium", "high", "xhigh", "max"],
  codex: ["low", "medium", "high", "xhigh", "max", "ultra"],
};

/* The effort levels an ACP agent offers for one model, as its Worker read them; null until then. They are kept here,
   because the Worker reads them again after every change to the executor and reports none meanwhile. */
const acpEffortsSeen = new Map(); // agentId + model -> levels
function acpEffortLevels(worker, model = worker?.model_hint) {
  const key = `${worker?.node_id}/${worker?.agent_id} ${model || ""}`;
  if (Array.isArray(worker?.effort_levels) && (worker.model_hint || "") === (model || "")) acpEffortsSeen.set(key, worker.effort_levels);
  return acpEffortsSeen.get(key) || null;
}

function effortOptionsFor(type, acpLevels = null) {
  if (type === "acp" || type === "dsh") {
    const levels = type === "dsh" ? ["off", "low", "high", "max"] : acpLevels;
    return [EFFORT_OPTIONS[0], ...(levels || []).map((level) => EFFORT_OPTIONS.find((o) => o.value === level) || { value: level, label: level })];
  }
  const levels = EFFORTS_BY_PROVIDER[type];
  return levels ? EFFORT_OPTIONS.filter((o) => !o.value || levels.includes(o.value)) : EFFORT_OPTIONS;
}

function effectiveEffort(type, value, acpLevels = null) {
  const effort = (value || "").trim().toLowerCase();
  return effortOptionsFor(type, acpLevels).some((o) => o.value === effort) ? effort : "";
}

const PROVIDER_MODEL_PRESETS = {
  agy: [],
  codex: [],
  claude_code: [],
  dsh: [],
  cursor: [],
  aider: [],
};
const CONNECTOR_OPTIONS = ["local", "tailscale_worker", "ssh", "http_mcp"];
const ENV_TYPES = ["local", "ssh", "tailscale", "docker", "wsl", "k8s", "cloud_sandbox"];

const TASK_STATUS_META = {
  AWAITING_APPROVAL: { icon: "🔒", get label() { return t("taskStatus.AWAITING_APPROVAL"); } },
  BLOCKED_DEPS: { icon: "🔒", get label() { return t("taskStatus.BLOCKED_DEPS"); } },
  QUEUED: { icon: "⏳", get label() { return t("taskStatus.QUEUED"); } },
  RUNNING: { icon: "🟡", get label() { return t("taskStatus.RUNNING"); } },
  IN_REVIEW: { icon: "🔍", get label() { return t("taskStatus.IN_REVIEW"); } },
  NEEDS_DECISION: { icon: "⚠️", get label() { return t("taskStatus.NEEDS_DECISION"); } },
  MERGE_VERIFYING: { icon: "🧪", get label() { return t("taskStatus.MERGE_VERIFYING"); } },
  MERGE_CONFLICT: { icon: "⚔️", get label() { return t("taskStatus.MERGE_CONFLICT"); } },
  ACCEPTED: { icon: "✅", get label() { return t("taskStatus.ACCEPTED"); } },
  FAILED: { icon: "🔴", get label() { return t("taskStatus.FAILED"); } },
  DROPPED: { icon: "🗑️", get label() { return t("taskStatus.DROPPED"); } },
};

/** Localized names for the Broker's raw task and run statuses; the raw value stays in the tooltip. */
const RAW_STATUS_LABELS = {
  get AWAITING_APPROVAL() { return t("rawStatus.AWAITING_APPROVAL"); },
  get PENDING_DEPS() { return t("rawStatus.PENDING_DEPS"); },
  get BLOCKED_DEPS() { return t("rawStatus.BLOCKED_DEPS"); },
  get QUEUED() { return t("rawStatus.QUEUED"); },
  get LEASED() { return t("rawStatus.LEASED"); },
  get RUNNING() { return t("rawStatus.RUNNING"); },
  get IN_REVIEW() { return t("rawStatus.IN_REVIEW"); },
  get NEEDS_DECISION() { return t("rawStatus.NEEDS_DECISION"); },
  get MERGE_VERIFYING() { return t("rawStatus.MERGE_VERIFYING"); },
  get MERGE_CONFLICT() { return t("rawStatus.MERGE_CONFLICT"); },
  get ACCEPTED() { return t("rawStatus.ACCEPTED"); },
  get CANCELLED() { return t("rawStatus.CANCELLED"); },
  get DROPPED() { return t("rawStatus.DROPPED"); },
  get FAILED_VERIFICATION() { return t("rawStatus.FAILED_VERIFICATION"); },
  get FAILED_HYGIENE() { return t("rawStatus.FAILED_HYGIENE"); },
  get FAILED_EXECUTOR() { return t("rawStatus.FAILED_EXECUTOR"); },
  get FAILED_ENVIRONMENT() { return t("rawStatus.FAILED_ENVIRONMENT"); },
  get FAILED_RETRYABLE() { return t("rawStatus.FAILED_RETRYABLE"); },
  get FAILED_EXHAUSTED() { return t("rawStatus.FAILED_EXHAUSTED"); },
  get PLANNING() { return t("rawStatus.PLANNING"); },
  get ACTIVE() { return t("rawStatus.ACTIVE"); },
  get COMPLETED() { return t("rawStatus.COMPLETED"); },
  get ABORTED() { return t("rawStatus.ABORTED"); },
  get PAUSED_CIRCUIT_OPEN() { return t("rawStatus.PAUSED_CIRCUIT_OPEN"); },
  get PAUSED_ENVIRONMENT() { return t("rawStatus.PAUSED_ENVIRONMENT"); },
  get VERIFYING() { return t("rawStatus.VERIFYING"); },
};

/** Node, Agent-health and circuit states from the Broker: localized label plus the shared status colour class. */
const NODE_STATUS_META = {
  ONLINE: { get label() { return t("nodeStatus.ONLINE"); }, cls: "IDLE" },
  OFFLINE: { get label() { return t("nodeStatus.OFFLINE"); }, cls: "OFFLINE" },
  PAIRED_OFFLINE: { get label() { return t("nodeStatus.PAIRED_OFFLINE"); }, cls: "OFFLINE" },
  PENDING: { get label() { return t("nodeStatus.PENDING"); }, cls: "UNKNOWN" },
};
const HEALTH_META = {
  READY: { get label() { return t("health.READY"); }, cls: "IDLE" },
  BUSY: { get label() { return t("health.BUSY"); }, cls: "RUNNING" },
  DEGRADED: { get label() { return t("health.DEGRADED"); }, cls: "FAULT" },
  OFFLINE: { get label() { return t("health.OFFLINE"); }, cls: "OFFLINE" },
};
const CIRCUIT_LABELS = {
  get CLOSED() { return t("circuit.CLOSED"); },
  get OPEN() { return t("circuit.OPEN"); },
};

function nodeStatusText(raw) {
  return NODE_STATUS_META[raw]?.label || raw || t("common.unknown");
}
function healthText(raw) {
  return HEALTH_META[raw]?.label || raw || t("common.unknown");
}

/** The Broker's own pause reasons in the reader's language; a reason someone wrote stays as written. */
function runPauseReasonText(reason) {
  const duration = /^Run exceeded its duration limit \(([\d.]+) h/.exec(String(reason || ""));
  return duration ? t("run.pausedDuration", { hours: duration[1] }) : String(reason || "");
}

function statusText(raw) {
  return RAW_STATUS_LABELS[raw] || raw || t("common.unknown");
}

/** Why a GitHub PR could not be opened (F45 `run.pr_failed` outcome), in plain words. */
function prOutcomeText(outcome) {
  const known = ["auth_failed", "not_found", "push_rejected", "nothing_to_compare", "disabled", "login_no_access", "login_reconnect"];
  return t(known.includes(outcome) ? `chat.prOutcome.${outcome}` : "chat.prOutcome.error");
}

function statusPill(raw, extraClass = "") {
  return `<span class="pill ${extraClass}" title="${esc(raw || "")}">${esc(statusText(raw))}</span>`;
}

/** F69: marks an exploration (tried on its own branch, never merged) wherever a task is listed. */
function explorePillHtml(task) {
  return task?.explore ? `<span class="pill pill-explore" title="${esc(t("explore.pillTitle"))}">${esc(t("explore.pill"))}</span>` : "";
}

/** F72: the effort asked for this task alone; without one the Agent card's applies and nothing is shown. */
function taskEffortPillHtml(task) {
  const effort = task?.reasoning_effort;
  return effort ? `<span class="pill" title="${esc(t("taskEffort.pillTitle"))}">${esc(t("taskEffort.pill", { effort }))}</span>` : "";
}

const LIVE_REVIEW_STATUSES = ["IN_REVIEW", "NEEDS_DECISION"];
const LIVE_RETRY_STATUSES = ["NEEDS_DECISION", "FAILED_EXHAUSTED", "CANCELLED", "MERGE_CONFLICT", "FAILED_EXECUTOR", "FAILED_RETRYABLE"];
const LIVE_TERMINAL_TASK_STATUSES = ["ACCEPTED", "CANCELLED", "DROPPED", "FAILED_EXHAUSTED"];
const LIVE_ARCHIVABLE_TASK_STATUSES = ["ACCEPTED", "CANCELLED", "DROPPED", "FAILED_EXHAUSTED"];
const LIVE_ARCHIVABLE_RUN_STATUSES = ["COMPLETED", "ABORTED"];

const BROKER_SSE_EVENT_TYPES = [
  "run.started",
  "run.owner_changed",
  "run.planning_requested",
  "run.dag_rejected",
  "run.completed",
  "run.reopened",
  "run.verifying",
  "run.verification_failed",
  "run.paused_circuit_open",
  "run.paused_environment",
  "run.resumed",
  "run.aborted",
  "run.archived",
  "run.unarchived",
  "task.archived",
  "task.unarchived",
  "project.archived",
  "project.unarchived",
  "project.deleted",
  "task.created",
  "task.permission_granted",
  "task.leased",
  "task.progress",
  "task.submitted",
  "task.needs_decision",
  "task.escalated",
  "task.policy_blocked",
  "task.failed_retryable",
  "task.failed_exhausted",
  "task.environment_retry",
  "task.quota_stuck",
  "task.quota_rerouted",
  "task.quota_wait_released",
  "task.accepted",
  "task.rejected",
  "task.cancelled",
  "task.merge_conflict",
  "task.merge_verifying",
  "integration.synced",
  "project.imported",
  "project.upstream_synced",
  "project.upstream_pushed",
  "timer_rule.fired",
  "timer_rule.disabled",
  "project.canvas_switched",
  "node.retired",
  "node.credentials_revoked",
  "worker.online",
  "worker.lease_expired",
  "node.paired",
  "node.executor_updated",
  "node.diagnostic_completed",
  "node.upgrade_requested",
  "node.upgrade_finished",
  "node.upgrade_failed",
  "brain.created",
  "brain.config_updated",
  "brain.revoked",
  "brain.token_rotated",
  "brain.turn_started",
  "brain.turn_failed",
  "brain.quota_waiting",
  "brain.turns_circuit_open",
];

const AGENT_STATE_LABELS = {
  get IDLE() { return t("agentState.IDLE"); },
  get RUNNING() { return t("agentState.RUNNING"); },
  get FAULT() { return t("agentState.FAULT"); },
  get OFFLINE() { return t("agentState.OFFLINE"); },
  get UNKNOWN() { return t("agentState.UNKNOWN"); },
};

const LIVE_RUN_COLORS = ["var(--run-1)", "var(--run-2)", "var(--run-3)", "var(--run-4)", "var(--run-5)", "var(--run-6)"];

const appState = {
  data: null,
  studioMode: "build", // "run" | "build"
  viewLayer: "project", // "infra" (L0 Global Infra Topology) | "project" (L1 Project Canvas)
  selection: null, // { type: 'card', id } | { type: 'edge', id } | { type: 'task', runId, taskId } | { type: 'infra_host', hostKey, nodeId } | { type: 'infra_edge', envId, workerNodeId } | null
  focusedRunId: null, // null = All Runs | string = focused Run ID
  taskSessionOpen: false,
  brokerPopoverOpen: false,
  canvasDropdownOpen: false,
  runMode: {
    detailView: "list", // "list" | "dag"
    completedExpanded: false,
    moreMenuOpen: false,
  },
  lastTaskRef: null, // { runId, taskId } remembered for Task Session Modal
  inspectorTab: "config",
  pan: { x: 20, y: 18 },
  zoom: 0.95,
  draggingCard: null,
  panning: null,
  connecting: null,
  syncModal: {
    previews: [],
    selectedAgentId: null,
    onlyAgentIds: null,
  },
  live: {
    connected: false,
    includeArchived: false,
    brains: [],
    brokerUrl: null,
    tailscale: null,
    reason: "",
    projectId: null,
    projectByCanvas: new Map(),
    mergeChecks: new Map(),
    mergeChecksRefresh: 0,
    integrationFeedback: new Map(),
    upstreamView: null, // F67: { projectId, loading, data, error } for the project open in the inspector; asked on opening, never polled
    projectRegistered: false,
    projects: [],
    // Every project of the Broker, archived ones included (slim): the list of projects on no canvas reads it.
    projectIndex: [],
    workerNodes: [],
    envLocks: {},
    workers: [],
    snapshot: null,
    mappedRuns: [],
    inbox: {
      projectId: null,
      items: [],
      total: 0,
      loaded: false,
      error: null,
    },
    inboxRefresh: 0,
    brainStatus: null, // { known, connected, last_seen_at, waiting } | null
    selectedTaskDetail: null, // { key, data }
    loadingTaskKey: null,
    eventSource: null,
    sseRefreshTimer: null,
    pollTimer: null,
  },
  nodeHub: {
    open: false,
    tab: "pair", // "pair" | "executors" | "debug"
    networkMode: "local",
    nodes: [],
    selectedNodeId: null,
    selectedAgentId: "",
    pairingResult: null,
    pairingRevealed: false,
    activeDiag: null,
    diagPollTimer: null,
  },
};

let saveTimer = null;
let saveSeq = 0;
let saveRequest = null;
let canvasDirty = false;
let canvasConflict = null;
let canvasRefreshing = false;

function isEditingInspector() {
  const active = document.activeElement;
  if (!active) return false;
  const buildInsp = document.getElementById("inspector-body");
  const inside = Boolean(buildInsp && buildInsp.contains(active));
  if (!inside) return false;
  const tag = (active.tagName || "").toUpperCase();
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || active.isContentEditable
    || Boolean(active.closest("#post-merge-form, #default-verification-form"));
}

/* Re-rendering a panel with innerHTML (live polling does this every few seconds) must not undo what the user is
 * typing. Fields the user has changed are marked; their values, and the caret of the focused one, are carried over
 * to the re-rendered fields with the same id or data-* attributes. */
function trackUserEdits(root) {
  if (!root || root.dataset.editTracking) return;
  root.dataset.editTracking = "1";
  const mark = (e) => {
    if (e.target.matches?.("input, textarea, select")) e.target.dataset.userEdited = "1";
  };
  root.addEventListener("input", mark);
  root.addEventListener("change", mark);
}

function _fieldKey(el) {
  if (el.id) return `#${el.id}`;
  const attrs = Array.from(el.attributes)
    .filter((a) => a.name.startsWith("data-") && a.name !== "data-user-edited")
    .map((a) => `${a.name}=${a.value}`);
  return attrs.length ? `${el.tagName}[${attrs.join("&")}]` : null;
}

function captureEditedFields(root) {
  const saved = { values: new Map(), focusKey: null, selection: null };
  if (!root) return saved;
  root.querySelectorAll("[data-user-edited]").forEach((el) => {
    const key = _fieldKey(el);
    if (key) saved.values.set(key, el.type === "checkbox" ? el.checked : el.value);
  });
  const active = document.activeElement;
  if (active && root.contains(active)) {
    saved.focusKey = _fieldKey(active);
    try {
      saved.selection = [active.selectionStart, active.selectionEnd];
    } catch {
      saved.selection = null;
    }
  }
  return saved;
}

function restoreEditedFields(root, saved) {
  if (!root || !saved) return;
  root.querySelectorAll("input, textarea, select").forEach((el) => {
    const key = _fieldKey(el);
    if (!key) return;
    if (saved.values.has(key)) {
      const value = saved.values.get(key);
      if (el.type === "checkbox") el.checked = value;
      else el.value = value;
      el.dataset.userEdited = "1";
    }
    if (key === saved.focusKey) {
      el.focus();
      if (saved.selection && saved.selection[0] != null) {
        try {
          el.setSelectionRange(saved.selection[0], saved.selection[1]);
        } catch {
          /* not a text field */
        }
      }
    }
  });
}

function forgetUserEdits(root) {
  root?.querySelectorAll("[data-user-edited]").forEach((el) => delete el.dataset.userEdited);
}

function bindTextInput(id, setter, { redraw = false } = {}) {
  const el = document.getElementById(id);
  if (!el) return;
  let composing = false;
  const commit = (val) => {
    setter(val);
    scheduleSave({ redrawCanvas: redraw });
    if (redraw) {
      renderCanvas();
      renderInventory();
    }
  };
  el.addEventListener("compositionstart", () => {
    composing = true;
  });
  el.addEventListener("compositionend", (e) => {
    composing = false;
    commit(e.target.value);
  });
  el.addEventListener("input", (e) => {
    if (composing || e.isComposing) return;
    commit(e.target.value);
  });
}

/* ---------------- API Helpers ---------------- */

/** F39: every Studio request names the UI language, so text the server makes comes back in it. */
function studioHeaders(headers = {}) {
  return { ...headers, "X-BSwat-Lang": typeof getLang === "function" ? getLang() : "zh" };
}

/** F56: a project card made in Studio starts with the UI language as its task language; the operator can change it. */
function defaultTaskLanguage() {
  return typeof getLang === "function" && getLang() === "en" ? "en" : "zh-CN";
}

async function apiFetch(url, options = {}) {
  const probingEnv = options.method === "POST" && /^\/api\/envs\/[^/]+\/probe$/.test(url);
  const canvas = probingEnv ? appState.data : null;
  const res = await fetch(url, {
    ...options,
    headers: studioHeaders({ "Content-Type": "application/json", ...(options.headers || {}) }),
  });
  if (typeof isSignedOut === "function" && isSignedOut(res)) {
    requestSignIn({ background: !options.method || options.method === "GET" });
  }
  const payload = await res.json();
  if (!res.ok) {
    const message = payload.error || (typeof payload.detail === "string" ? payload.detail : payload.detail?.message) || `HTTP ${res.status}`;
    throw Object.assign(new Error(message), { status: res.status, detail: payload.detail });
  }
  // Env probe handlers already apply the returned status to their live entity. Advance past that write only.
  if (canvas && canvas === appState.data && payload.state?._computed?.revision === canvas._computed?.revision + 1) {
    canvas._computed = payload.state._computed;
  }
  return payload;
}

/** Phone layout (F51, docs/14 §3.4): the same width as the CSS breakpoint for one column. */
function isPhoneLayout() {
  return typeof window !== "undefined" && typeof window.matchMedia === "function"
    && window.matchMedia("(max-width: 760px)").matches;
}

/** The Studio's own line icons (24px grid, drawn with the text colour). Only actions everyone recognises and can
 * undo go without words, and such a button always has a title and an aria-label. */
const UI_ICONS = {
  compose: '<path d="M12 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/><path d="M18.4 2.6a2.1 2.1 0 0 1 3 3L12.5 14.5 8 16l1.5-4.5Z"/>',
  folder: '<path d="M3 6a2 2 0 0 1 2-2h4l2 3h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>',
  refresh: '<path d="M21 12a9 9 0 1 1-2.7-6.4L21 8"/><path d="M21 3v5h-5"/>',
  retry: '<path d="M3 12a9 9 0 1 0 2.7-6.4L3 8"/><path d="M3 3v5h5"/>',
  archive: '<rect x="2" y="3" width="20" height="5" rx="1"/><path d="M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8M10 12h4"/>',
  unarchive: '<rect x="2" y="3" width="20" height="5" rx="1"/><path d="M4 8v11a2 2 0 0 0 2 2h2M20 8v11a2 2 0 0 1-2 2h-2M9 15l3-3 3 3M12 12v9"/>',
  options: '<path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/>',
  send: '<path d="M12 19V5M5 12l7-7 7 7"/>',
  back: '<path d="m15 18-6-6 6-6"/>',
  more: '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
  close: '<path d="M18 6 6 18M6 6l12 12"/>',
  up: '<path d="m6 15 6-6 6 6"/>',
  down: '<path d="m6 9 6 6 6-6"/>',
};

function uiIcon(name, size = 18) {
  return `<svg class="ui-icon" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${UI_ICONS[name] || ""}</svg>`;
}

/** Put the icon into every static element marked `data-ui-icon` (index.html). */
function fillUiIcons(root = document) {
  root.querySelectorAll?.("[data-ui-icon]").forEach((el) => { el.innerHTML = uiIcon(el.dataset.uiIcon); });
}

/** Buttons behind a "more" menu: the phone form of a row that has no room for them. `buttons` is ready HTML. */
function moreMenuHtml(buttons) {
  if (!buttons.length) return "";
  return `<details class="more-menu"><summary class="btn btn-ghost btn-square" title="${esc(t("phone.more"))}" aria-label="${esc(t("phone.more"))}">${uiIcon("more", 20)}</summary><div class="more-menu-list">${buttons.join("")}</div></details>`;
}

/** A touch screen without a precise pointer: its soft keyboard has no Shift+Enter. */
function isTouchInput() {
  return typeof window !== "undefined" && typeof window.matchMedia === "function"
    && window.matchMedia("(pointer: coarse)").matches;
}

/** On a phone the canvas keeps its layout (docs/14 §3.4): cards are neither moved nor connected, only their settings change. */
function isCanvasLayoutLocked() {
  return typeof appState !== "undefined" && appState.studioMode === "build" && isPhoneLayout();
}

function showToast(message, kind = "info") {
  const wrap = document.getElementById("toast-container");
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.textContent = message;
  wrap.appendChild(el);
  setTimeout(() => {
    el.style.opacity = "0";
    el.style.transition = "opacity 0.25s ease";
    setTimeout(() => el.remove(), 260);
  }, 3400);
}

function fetchCanvasState() {
  return apiFetch("/api/state", { cache: "no-store" });
}

/* The server names a new instance's canvas in English; it cannot know the interface language. While nothing has been
 * built (one canvas with a default name, no cards, an empty inventory) the canvas takes the default name of the
 * interface language. A canvas the user has renamed or put anything on is stored data and keeps its name (B122). */
function localizeUntouchedCanvasName(state) {
  const canvases = state?.canvases || [];
  const inv = state?.inventory || {};
  const canvas = canvases[0];
  if (canvases.length !== 1 || canvas.cards?.length || canvas.edges?.length || canvas.description) return false;
  if (inv.agents?.length || inv.projects?.length || inv.envs?.length) return false;
  const defaults = Object.values(I18N_MESSAGES).map((messages) => messages["build.defaultCanvasName"]);
  const wanted = t("build.defaultCanvasName");
  if (canvas.name === wanted || !defaults.includes(canvas.name)) return false;
  canvas.name = wanted;
  return true;
}

function applyFetchedCanvas(state) {
  appState.data = state;
  // Prevent inspector re-rendering from restoring a previous value over the fetched state.
  const inspector = document.getElementById("inspector-body");
  if (inspector?.dataset) delete inspector.dataset.inspectorSelectionKey;
}

function clearSaveTimer() {
  clearTimeout(saveTimer);
  saveTimer = null;
}

function showCanvasConflict() {
  const banner = document.createElement("div");
  banner.className = "toast toast-error";
  banner.setAttribute("role", "alert");
  const message = document.createElement("span");
  message.dataset.i18n = "core.canvasConflict";
  message.textContent = t(message.dataset.i18n);
  const reload = document.createElement("button");
  reload.type = "button";
  reload.className = "btn btn-secondary btn-sm";
  reload.dataset.i18n = "core.reloadCanvas";
  reload.textContent = t(reload.dataset.i18n);
  reload.addEventListener("click", async () => {
    reload.disabled = true;
    let state;
    try {
      state = await fetchCanvasState();
    } catch (err) {
      reload.disabled = false;
      showToast(t("core.reloadCanvasFailed", { message: err.message }), "error");
      return;
    }
    applyFetchedCanvas(state);
    appState.selection = null;
    canvasDirty = false;
    canvasConflict = null;
    banner.remove();
    renderAll({ forceInspector: true });
  });
  banner.append(message, " ", reload);
  document.getElementById("toast-container").appendChild(banner);
}

function saveCanvas(seq, replacement) {
  const previous = saveRequest || Promise.resolve();
  const request = previous.catch(() => {}).then(async () => {
    if (canvasConflict) throw canvasConflict;
    const canvas = appState.data;
    const baseRevision = canvas._computed.revision;
    let updated;
    try {
      updated = await apiFetch("/api/state", {
        method: "PUT",
        body: JSON.stringify({ ...(replacement ?? canvas), _computed: undefined, base_revision: baseRevision }),
      });
    } catch (err) {
      if (err.status === 409) {
        clearSaveTimer();
        err.message = t("core.canvasConflict");
        canvasConflict = err;
        showCanvasConflict();
      } else if (err.detail?.code === "unfinished_runs") {
        // F61: the save would take a project with unfinished runs away from its governing canvas.
        err.message = t("gov.saveBlockedRuns", { list: governingBlockedRunsList(err.detail.projects) });
      }
      throw err;
    }
    // Keep live entity references for input handlers and retain a newer state installed by another action.
    if (appState.data === canvas && canvas._computed.revision === baseRevision) {
      if (replacement && seq === saveSeq) appState.data = updated;
      else canvas._computed = updated._computed;
    }
    if (seq === saveSeq) canvasDirty = false;
  }).finally(() => {
    if (saveRequest === request) saveRequest = null;
  });
  saveRequest = request;
  return request;
}

async function refreshCanvasIfIdle(revision) {
  const idle = () => !canvasDirty && !canvasConflict && saveTimer === null && !saveRequest
    && !appState.draggingCard && !appState.connecting;
  const canvas = appState.data;
  const baseRevision = canvas?._computed?.revision;
  if (!(revision > baseRevision) || canvasRefreshing || !idle()) return false;
  const seq = saveSeq;
  canvasRefreshing = true;
  try {
    const updated = await fetchCanvasState();
    if (!idle() || seq !== saveSeq || appState.data !== canvas || !(updated._computed?.revision > canvas._computed.revision)) {
      return false;
    }
    applyFetchedCanvas(updated);
    return true;
  } catch {
    return false;
  } finally {
    canvasRefreshing = false;
  }
}

function scheduleSave({ redrawCanvas = true } = {}) {
  if (canvasConflict) return;
  clearSaveTimer();
  canvasDirty = true;
  const mySeq = ++saveSeq;
  saveTimer = setTimeout(async () => {
    saveTimer = null;
    try {
      await saveCanvas(mySeq);
      if (mySeq !== saveSeq) return;
      const canvas = getActiveCanvas();
      const targetProjectId =
        (typeof getRunModeProjectId === "function" ? getRunModeProjectId() : null) ||
        getCanvasLiveProjectId(canvas) ||
        canvas?.id;
      if (appState.live.projectId !== targetProjectId) {
        await refreshLiveSnapshot({ silent: true });
      }
      renderTopbar();
      if (typeof renderBuildToolbar === "function") renderBuildToolbar();
      if (redrawCanvas) {
        if (appState.studioMode === "run") {
          if (typeof renderRunMode === "function") renderRunMode();
        } else {
          renderInventory();
          renderCanvas();
        }
      }
    } catch (err) {
      if (err.status !== 409) showToast(t("core.saveFailed", { message: err.message }), "error");
    }
  }, 450);
}

async function saveNow(state) {
  if (canvasConflict) throw canvasConflict;
  if (state !== undefined && (state === null || typeof state !== "object" || Array.isArray(state))) {
    throw new TypeError(t("core.invalidCanvas"));
  }
  clearSaveTimer();
  canvasDirty = true;
  return saveCanvas(++saveSeq, state);
}

/** Send unsaved canvas edits now, or wait for a save already on its way. */
async function flushCanvasSave() {
  if (canvasDirty) return saveNow();
  if (saveRequest) await saveRequest;
}

/* ---------------- Data Accessors ---------------- */

function getActiveCanvas() {
  const canvases = appState.data?.canvases || [];
  const canvas = canvases.find((c) => c.id === appState.data.active_canvas_id) || canvases[0];
  return canvas;
}

function getCanvasProjects(canvas) {
  const projectEntities = new Map((appState.data?.inventory?.projects || []).map((card) => [card.id, card]));
  const projects = new Map();
  for (const card of canvas?.cards || []) {
    if (card.kind !== "project") continue;
    const project = projectEntities.get(card.entity_id);
    if (project?.project_id && !projects.has(project.project_id)) projects.set(project.project_id, project.name);
  }
  return projects;
}

function getCanvasLiveProjectId(canvas) {
  const projects = getCanvasProjects(canvas);
  const selected = appState.live.projectByCanvas.get(canvas?.id);
  return projects.has(selected) ? selected : projects.keys().next().value;
}

/* ---------------- F61: one governing canvas per project ---------------- */

function canvasDisplayName(canvasId) {
  const canvas = (appState.data?.canvases || []).find((c) => c.id === canvasId);
  return canvas ? canvas.name || t("canvas.unnamed") : canvasId || "";
}

/** One option of the top bar's canvas selector: the canvas name and its project(s). */
function canvasOptionLabel(canvas) {
  const projects = [...getCanvasProjects(canvas).entries()].map(([projectId, name]) => name || projectId);
  const name = canvas?.name || t("canvas.unnamed");
  return projects.length ? t("gov.canvasOption", { name, projects: projects.join(t("chat.listSep")) }) : t("gov.canvasOptionEmpty", { name });
}

/** How the canvas stands to the project, as the server computed it (`_computed.project_canvases`): "governing",
 *  "other" (another canvas governs it) or "none" (it is on several canvases and none governs it: its permissions are
 *  withdrawn). Null when the server does not list the project on that canvas, e.g. a card not saved yet. */
function projectGoverningOn(projectId, canvasId) {
  const info = appState.data?._computed?.project_canvases?.[projectId];
  if (!info || !canvasId || !(info.canvas_ids || []).includes(canvasId)) return null;
  const governingId = info.governing_canvas_id || null;
  return { projectId, canvasId, governingId, status: governingId === canvasId ? "governing" : governingId ? "other" : "none" };
}

/** The projects on this canvas that it does not govern. */
function canvasUngovernedProjects(canvas) {
  return [...getCanvasProjects(canvas).keys()]
    .map((projectId) => projectGoverningOn(projectId, canvas?.id))
    .filter((governing) => governing && governing.status !== "governing");
}

/** The short real-state line on a project card and in its inspector. */
function governingLineText(governing) {
  if (!governing) return "";
  if (governing.status === "governing") return t("gov.lineGoverning");
  return governing.status === "other" ? t("gov.lineOther", { canvas: canvasDisplayName(governing.governingId) }) : t("gov.lineNone");
}

/** The notice on a canvas that does not govern one of its projects. */
function governingNoticeText(governing) {
  return governing.status === "other"
    ? t("gov.noticeOther", { project: governing.projectId, canvas: canvasDisplayName(governing.governingId) })
    : t("gov.noticeNone", { project: governing.projectId });
}

function governingBlockedRunsList(projects) {
  return Object.entries(projects || {}).map(([projectId, runs]) => `${projectId} (${(runs || []).join(", ")})`).join("; ");
}

/** B129: does the project have code yet, as the Broker records it. Importing from a node (with the minutes so far),
 *  the import failed, or still waiting; null once it has code or when the Broker does not know the project. */
function projectCodeState(projectId) {
  const project = (appState.live.projects || []).find((p) => p.project_id === projectId);
  if (!project || project.integration_commit) return null;
  const op = project.node_import || null;
  if (op && (op.status === "PENDING" || op.status === "RUNNING")) {
    const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(op.started_at)) / 60000));
    return { tone: "importing", op, text: t(op.status === "PENDING" ? "pd.importWaitingNode" : "pd.importingFromNode", { node: op.node_id, minutes }) };
  }
  if (op && op.status === "FAILED") {
    return { tone: "fault", op, text: t("pd.importFromNodeFailed", { node: op.node_id }) };
  }
  // F67: created from a git address and the fetch has not finished (it failed, or the Broker restarted during it).
  if (project.config?.upstream) return { tone: "", op: null, upstream: true, text: t("upstream.awaitingFetch", { url: project.config.upstream.url }) };
  return { tone: "", op: null, text: t("pd.awaitingImport") };
}

function getAllInventoryMap() {
  const map = new Map();
  if (!appState.data) return map;
  for (const bucket of ["agents", "projects", "envs"]) {
    for (const item of appState.data.inventory[bucket] || []) {
      map.set(item.id, item);
    }
  }
  return map;
}

function getAgentComputed(agentId) {
  return appState.data?._computed?.active_canvas_compiled?.[agentId] || null;
}

/** Preset base_prompt for a new Agent card (F40; texts come from ma_studio/agent_prompts.py via _computed).
 *  role: "brain" | "executor" | "reviewer". Empty when the server has not sent the presets. */
function defaultAgentPrompt(role, providerType) {
  const byRole = appState.data?._computed?.default_agent_prompts?.[role] || {};
  return byRole[providerType] || byRole["*"] || "";
}

/** Old cards can carry the preset text. New cards follow the role with an empty base_prompt. */
function matchingPromptRole(text, role) {
  const normalize = (s) => String(s || "").trim().replace(/\r\n?/g, "\n");
  const value = normalize(text);
  const presets = appState.data?._computed?.default_agent_prompts || {};
  if (!value) return role;
  return [role, "reviewer"].find((key) =>
    Object.values(presets[key] || {}).some((p) => normalize(p) === value));
}

/** Keep the reviewer selection on provider changes until the card becomes a Brain. */
function followPresetPrompt(agent, previousRole) {
  const preset = matchingPromptRole(agent.base_prompt, previousRole);
  if (!preset) return;
  agent.base_prompt = preset === "reviewer" && !getCanvasAgentRoleInfo(agent).isBrain
    ? defaultAgentPrompt("reviewer", agent.provider?.type) : "";
}

/** The file each CLI reads standing instructions from (mirrors ma_core/instruction_files.py). */
const INSTRUCTION_FILE_BY_PROVIDER = { claude_code: "CLAUDE.local.md", codex: "AGENTS.md", agy: "GEMINI.md", dsh: "AGENTS.local.md" };

/** A Brain gets its instructions with its session, an executor with every task (U5): no Agent is ever out of date. */
function topologyDeliveryText(agent) {
  if (getCanvasAgentRoleInfo(agent).isBrain) return t("core.deliveryBrainSession");
  const file = INSTRUCTION_FILE_BY_PROVIDER[agent.provider?.type];
  return file
    ? t("core.deliveryExecFile", { file })
    : t("core.deliveryExecCustom");
}

/** A version before session delivery wrote this Agent's block into a file in its working directory, and Studio
 *  recorded where. It is no longer read as the Brain's instructions; the operator can have its node remove it. */
function agentHasOldInstructionFile(agent) {
  return Boolean(agent.sync_state?.last_sent?.path);
}

function esc(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

// F32: executor usage as the CLIs report it (summed over attempts and fix rounds by the Broker).
function fmtTokens(n) {
  const v = Number(n) || 0;
  if (v < 1000) return String(v);
  if (v < 1e6) return `${(v / 1000).toFixed(v < 1e4 ? 1 : 0)}k`;
  return `${(v / 1e6).toFixed(1)}M`;
}

function usageTokenTotal(usage) {
  const u = usage || {};
  return ["input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"]
    .reduce((sum, key) => sum + (Number(u[key]) || 0), 0);
}

function usageSummaryText(usage) {
  const u = usage || {};
  const parts = [];
  if (Number(u.cost_usd) > 0) parts.push(`≈$${Number(u.cost_usd).toFixed(2)}`);
  const tokens = usageTokenTotal(u);
  if (tokens > 0) parts.push(`${fmtTokens(tokens)} token`);
  return parts.join(" · ");
}

function usageTitleText(usage) {
  const u = usage || {};
  const rows = [
    [t("core.usageInput"), u.input_tokens],
    [t("core.usageCacheRead"), u.cache_read_tokens],
    [t("core.usageCacheWrite"), u.cache_write_tokens],
    [t("core.usageOutput"), u.output_tokens],
    [t("core.usageReasoning"), u.reasoning_tokens],
    [t("core.usageTurns"), u.num_turns],
  ].filter(([, v]) => Number(v) > 0).map(([k, v]) => t("core.usageRow", { key: k, value: Number(v).toLocaleString() }));
  if (Number(u.cost_usd) > 0) {
    rows.push(t("core.usageCost", { cost: Number(u.cost_usd).toFixed(4) }));
  }
  rows.push(t("core.usageNote"));
  return rows.join("\n");
}

function usagePillHtml(usage, label) {
  const text = usageSummaryText(usage);
  const resolvedLabel = label === undefined ? t("core.usageLabel") : label;
  return text ? `<span class="pill usage-pill" title="${esc(usageTitleText(usage))}">${esc(resolvedLabel)} ${esc(text)}</span>` : "";
}

/** A project and an environment: an edge between them has no effect (the compilers skip it). */
function isProjectEnvPair(a, b) {
  return [a?.kind, b?.kind].sort().join("+") === "env+project";
}

function getAllowedEdgePermissions(sourceEntity, targetEntity) {
  const a = sourceEntity?.kind || "agent";
  const b = targetEntity?.kind || "agent";
  const pair = [a, b].sort().join("+");
  let allowedValues;
  let pairLabel;
  if (pair === "agent+agent") {
    allowedValues = ["delegate", "peer", "review-only"];
    pairLabel = t("core.pairAgentAgent");
  } else if (pair === "agent+project") {
    allowedValues = ["worktree-rw", "read-write", "read-only"];
    pairLabel = t("core.pairAgentProject");
  } else if (pair === "agent+env") {
    allowedValues = ["exec", "inspect-only", "hosted-on"];
    pairLabel = t("core.pairAgentEnv");
  } else if (pair === "env+project") {
    // Nothing to grant here: code lives in the Broker's repository and executors work in worktrees on their own
    // node, so no permission between a project and an environment has an effect. An edge saved by an older version
    // still shows, with its stored permission, and can be deleted.
    allowedValues = [];
    pairLabel = t("core.pairProjectEnv");
  } else if (pair === "env+env") {
    allowedValues = ["network-reachable", "hosted-on"];
    pairLabel = t("core.pairEnvEnv");
  } else if (pair === "project+project") {
    allowedValues = ["read-only", "read-write", "peer"];
    pairLabel = t("core.pairProjectProject");
  } else {
    allowedValues = PERMISSION_OPTIONS.map((o) => o.value);
    pairLabel = `${a} ↔ ${b}`;
  }
  const byVal = new Map(PERMISSION_OPTIONS.map((o) => [o.value, o]));
  const options = allowedValues.map((v) => byVal.get(v)).filter(Boolean);
  return { options, pairLabel };
}

/* The default of a new edge, or null where no connection is offered. The note is in the interface language at the
 * time the edge is drawn, and stored with the edge. The
 * compiler writes an untouched Chinese default in English (compiler.py: _CHINESE_DEFAULTS_IN_ENGLISH; keep the two
 * in step) (B122). */
function defaultEdgeConfig(sourceEntity, targetEntity) {
  const pair = [sourceEntity.kind, targetEntity.kind];
  if (pair[0] === "agent" && pair[1] === "agent") {
    return { direction: "directed", permission: "delegate", note: t("core.edgeNote.agentAgent") };
  }
  if (pair.includes("agent") && pair.includes("project")) {
    return { direction: "bidirectional", permission: "worktree-rw", note: t("core.edgeNote.agentProject") };
  }
  if (pair.includes("agent") && pair.includes("env")) {
    return { direction: "bidirectional", permission: "exec", note: t("core.edgeNote.agentEnv") };
  }
  if (isProjectEnvPair(sourceEntity, targetEntity)) return null;  // no such connection: see getAllowedEdgePermissions
  if (pair[0] === "project" && pair[1] === "project") {
    return { direction: "bidirectional", permission: "read-only", note: t("core.edgeNote.projectProject") };
  }
  return { direction: "bidirectional", permission: "network-reachable", note: t("core.edgeNote.envEnv") };
}

/** B162: "3 files outside the change scope: a, b, c and 1 more", or "" when there are none. */
function scopeOutsideText(count, files) {
  const names = Array.isArray(files) ? files.map((f) => String(f || "").trim()).filter(Boolean) : [];
  const total = Math.max(Number(count) || 0, names.length);
  if (!total) return "";
  const shown = names.slice(0, 5);
  const list = shown.join(t("common.listSep")) + (total > shown.length && shown.length ? t("scope.outsideMore", { count: total - shown.length }) : "");
  return list ? t("scope.outside", { count: total, files: list }) : t("scope.outsideCountOnly", { count: total });
}

/** B163: where a re-queued task's next attempt starts ("new session, from the task's starting commit"), or "". */
function taskStartText(start) {
  if (!start || typeof start !== "object" || !start.code) return "";
  const files = Number(start.files);
  const code = start.code === "branch" && Number.isFinite(files) && start.files != null
    ? t("start.code.branchFiles", { files })
    : t(`start.code.${["base", "branch", "worktree", "merge", "integration"].includes(start.code) ? start.code : "base"}`);
  return t("start.join", { session: t(start.session === "continue" ? "start.session.continue" : "start.session.new"), code });
}
