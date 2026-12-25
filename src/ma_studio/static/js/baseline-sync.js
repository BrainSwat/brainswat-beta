/* Topology Studio · the "Sync ↓" action of the project inspector (B136), the counterpart of "Deliver ↑" (deliver.js). Classic script sharing the global scope; load order is set in index.html. */

/*
 * B136: one "Sync" action. The Broker decides what it does from the project's recorded source
 * (GET /api/live/projects/{id}/sync): bring the new commits of the source repository's main branch, of the upstream
 * branch, or of a node's repository into the integration branch, or snapshot a plain folder again. History that
 * diverged is merged (verified first when the project verifies task merges); a conflict changes nothing and offers a
 * CONFLICT_RESOLVE task. The plan is read on opening and after an action, never polled.
 */
const syncPlans = new Map(); // projectId -> { plan, loading, at }

async function loadSyncPlan(projectId, onLoaded = () => {}) {
  const entry = syncPlans.get(projectId) || {};
  entry.loading = true;
  syncPlans.set(projectId, entry);
  try {
    entry.plan = await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/sync`, { cache: "no-store" });
  } catch (err) {
    entry.plan = { kind: null, available: false, reason: err.message, reason_code: null, details: {} };
  } finally {
    entry.loading = false;
    entry.at = Date.now();
  }
  onLoaded(entry.plan);
  // The project's card shows the undelivered count of the same plan.
  if (appState.studioMode === "build" && !appState.draggingCard && !appState.connecting
      && document.getElementById("canvas-stage")) renderCanvas();
  return entry.plan;
}

/** The open inspector's redraw, so that something else that changes the answer (a host token saved, the
 *  Integrations window closed) can have the plan read again. */
let syncPlanRedraw = null; // { projectId, redraw }

function refreshSyncPlan(projectId) {
  if (!projectId || !appState.live.connected) return;
  loadSyncPlan(projectId, syncPlanRedraw?.projectId === projectId ? syncPlanRedraw.redraw : () => {});
}

/** The plan read for this project, or null; read again when never read or older than `maxAgeMs`. */
function syncPlanFor(projectId, onLoaded, maxAgeMs = 15000) {
  const entry = syncPlans.get(projectId);
  if (!entry || (!entry.loading && Date.now() - (entry.at || 0) > maxAgeMs)) loadSyncPlan(projectId, onLoaded);
  return entry?.plan || null;
}

/** The number on the button: a count of commits, or null when it is not known or not a count (a plain folder). */
function syncCount(plan) {
  return plan && Number.isFinite(plan.behind) ? plan.behind : null;
}

/** What a click does, in one sentence with the real names; when it cannot, why. Pure. */
function syncSentence(plan) {
  if (!plan) return t("sync.loading");
  const d = plan.details || {};
  const params = { ...d, integration: plan.integration_branch || "agent/integration", n: plan.behind ?? 0, ahead: plan.ahead ?? 0 };
  if (!plan.available) {
    const key = plan.reason_code ? `sync.why.${plan.reason_code}` : "";
    const text = key ? t(key, params) : "";
    return t("sync.cannot", { reason: text && text !== key ? text : plan.reason || t("deliver.why.unknown") });
  }
  let does;
  if (plan.kind === "local_git") does = t(plan.behind == null ? "sync.does.local_git_unknown" : "sync.does.local_git", params);
  else if (plan.kind === "upstream") does = t(plan.behind == null ? "sync.does.upstream_unknown" : "sync.does.upstream", params);
  else if (plan.kind === "several") {
    const moved = (plan.sources || []).filter((place) => place.changed).map((place) => place.folder);
    does = t(moved.length ? "sync.does.several" : "sync.does.several_unknown", { ...params, places: moved.join(", ") });
  } else if (plan.kind === "local_folder") does = t("sync.does.local_folder", params);
  else does = t(plan.kind === "node_folder" ? "sync.does.node_folder" : "sync.does.node_git", { ...params, node: d.node_id });
  // Enabled with the number hidden: why it is not known (a failed check, or a node that cannot be asked now).
  if ((plan.reason_code === "check_failed" || plan.reason_code === "node") && plan.reason) does += ` ${t("sync.unknownCount", { reason: plan.reason })}`;
  return does;
}

/** What happens when the two sides diverged, for the confirmation. Pure. */
function syncMergeNote(plan) {
  if (!plan || !(plan.ahead > 0)) return "";
  return t(plan.merge_verified ? "sync.note.mergeVerified" : "sync.note.mergeUnverified", { ahead: plan.ahead, integration: plan.integration_branch || "agent/integration" });
}

function syncButtonHtml(plan, { attrs = "", tipId, readOnly = false, cls = "btn-primary" } = {}) {
  const sentence = syncSentence(plan);
  return arrowButtonHtml({
    direction: "down", label: t("sync.btn"), count: syncCount(plan), sentence, disabled: !plan || !plan.available || readOnly,
    loading: !plan, attrs, cls, tipId, showWhy: Boolean(plan && !plan.available && plan.reason_code !== "up_to_date"),
  });
}

/* ---------------- a conflict, and its task ---------------- */

function syncShort(sha) {
  return String(sha || "").slice(0, 8);
}

/** The open runs of this project Studio knows of (its snapshot), for "add to this run". */
function syncOpenRuns(projectId) {
  const snap = appState.live.snapshot;
  if (!snap || snap.project_id !== projectId) return [];
  const open = new Set(["ACTIVE", "PLANNING", "PAUSED_CIRCUIT_OPEN", "PAUSED_ENVIRONMENT", "VERIFYING"]);
  return (snap.runs || []).filter((run) => open.has(run.status)).map((run) => ({ run_id: run.run_id, title: run.title || run.goal || run.run_id }));
}

/** What a sync brought in, named in the operator's language from the plan's real names; the Broker's own label
 * when the plan read now is of another kind. Pure. */
function syncLabel(plan, kind, label) {
  const d = plan?.details || {};
  if (!plan || plan.kind !== kind) return label || "";
  const text = t(`sync.label.${kind}`, { ...d, node: d.node_id });
  return text === `sync.label.${kind}` ? label || "" : text;
}

/** The conflict a sync left, with what can be done about it; "" when there is none. Pure but for i18n. */
function syncConflictHtml(projectId, plan, agents, { canDispatch, hasVerify, readOnly }) {
  const open = plan?.open_sync;
  if (!open || open.status !== "CONFLICT") return "";
  const integration = plan.integration_branch || "agent/integration";
  const files = (open.conflict_files || []).map((f) => `<li><code>${esc(f)}</code></li>`).join("");
  const head = `<div class="sync-conflict-title">${esc(t("sync.conflict.title", { label: syncLabel(plan, open.kind, open.label), sha: syncShort(open.baseline_commit), integration }))}</div><ul class="sync-conflict-files">${files}</ul>`;
  // A task that ended without being accepted (failed, cancelled, dropped) leaves the conflict open: offer another.
  const ended = open.task && ["CANCELLED", "DROPPED", "FAILED_EXHAUSTED"].includes(open.task.status);
  if (open.task && !ended) {
    return `<div class="sync-conflict" id="project-sync-conflict" role="status">${head}<div class="muted text-xs">${esc(t("sync.conflict.dispatched", { task: open.task.task_id, status: open.task.status || "" }))}</div></div>`;
  }
  const endedNote = ended ? `<div class="text-xs is-warn">${esc(t("sync.conflict.ended", { task: open.task.task_id, status: open.task.status }))}</div>` : "";
  if (!hasVerify) {
    return `<div class="sync-conflict" id="project-sync-conflict" role="status">${head}${endedNote}<div class="text-xs is-warn">${esc(t("sync.conflict.needVerify"))}</div></div>`;
  }
  const runs = syncOpenRuns(projectId);
  const agentOptions = (agents || []).map((a) => `<option value="${esc(a)}">${esc(a)}</option>`).join("");
  const runOptions = [`<option value="">${esc(t("sync.conflict.newRun", { label: open.label, integration }))}</option>`]
    .concat(runs.map((run) => `<option value="${esc(run.run_id)}">${esc(t("sync.conflict.inRun", { title: run.title }))}</option>`)).join("");
  const off = !canDispatch || readOnly || !agentOptions ? "disabled" : "";
  return `<div class="sync-conflict" id="project-sync-conflict" role="status">${head}${endedNote}
    <div class="muted text-xs">${esc(t("sync.conflict.offer"))}</div>
    <div class="sync-conflict-row">
      <select id="sel-sync-conflict-agent" class="select" aria-label="${esc(t("sync.conflict.agentLabel"))}" ${off}>${agentOptions || `<option value="">${esc(t("sync.conflict.noAgent"))}</option>`}</select>
      <select id="sel-sync-conflict-run" class="select" aria-label="${esc(t("sync.conflict.runLabel"))}" ${off}>${runOptions}</select>
      <button type="button" id="btn-sync-conflict-task" class="btn btn-primary btn-sm" data-sync-id="${esc(open.sync_id)}" ${off}>${esc(t("sync.conflict.dispatchBtn"))}</button>
    </div>
  </div>`;
}

/** The sentence the conflict task's confirmation shows. Pure. */
function syncConflictConfirmText(open, agent, integration, runTitle, plan = null) {
  return t("sync.conflict.confirm", {
    agent, sha: syncShort(open.baseline_commit), label: syncLabel(plan, open.kind, open.label), integration,
    files: (open.conflict_files || []).join(", "), run: runTitle,
  });
}

/* ---------------- the click ---------------- */

/** The outcome of a sync in one sentence. Pure. */
function syncOutcomeText(kind, res, plan) {
  const integration = plan?.integration_branch || "agent/integration";
  const params = { integration, sha: syncShort(res.integration_commit), old: syncShort(res.old_commit), label: syncLabel(plan, kind, res.label) };
  if (res.outcome === "up_to_date") return t("sync.done.up_to_date", params);
  if (res.outcome === "fast_forward") return t("sync.done.fast_forward", params);
  if (res.outcome === "merged") return t(res.verified ? "sync.done.merged_verified" : "sync.done.merged_unverified", params);
  if (res.outcome === "verifying") return t("sync.done.verifying", params);
  if (res.outcome === "not_verified") return t("sync.done.not_verified", { ...params, reason: res.reason || res.summary || res.message || "" });
  if (res.outcome === "conflict") return t("sync.done.conflict", { ...params, files: (res.conflict_files || []).join(", ") });
  return res.message || res.summary || String(res.outcome || "");
}

/** Wait for a merge being verified on a Worker; resolves to the sync's record once it is decided (or null when
 *  nobody waits any more). The Broker fails a check the Worker never answers, so this ends. */
async function syncWaitVerified(projectId, syncId, onStep, stillWanted = () => true) {
  for (;;) {
    if (!stillWanted()) return null;
    const record = await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/sync/${encodeURIComponent(syncId)}`, { cache: "no-store" });
    if (record.status !== "VERIFYING") return record;
    onStep(t("sync.step.verify"));
    await new Promise((resolve) => setTimeout(resolve, 1500));
  }
}

/**
 * Sync: read the plan again, confirm with its sentence, call the route and wait for the outcome. Resolves to
 * { ok, message, conflict } or null when not confirmed; a refusal rejects with the Broker's reason.
 */
async function runSync(projectId, onStep = () => {}) {
  const plan = await loadSyncPlan(projectId);
  const sentence = syncSentence(plan);
  if (!plan.available) throw new Error(sentence);
  const note = syncMergeNote(plan);
  if (!confirm(t("sync.confirm", { does: sentence }) + (note ? `\n\n${note}` : ""))) return null;
  const pid = encodeURIComponent(projectId);
  const started = await apiFetch(`/api/live/projects/${pid}/sync`, { method: "POST" });
  let res = started;
  if (started.kind === "upstream") {
    res = await upstreamWaitJob(projectId, (step) => onStep(t(`sync.step.${step}`)));
    if (!res || res.outcome === "failed" || res.code) throw new Error(upstreamErrorText(res));
  } else if (started.operation) {
    const done = await pdWaitForOperation(started.operation.diag_id, () => onStep(t("sync.step.node", { node: plan.details?.node_id || "" })), () => true);
    if (done.status !== "PASSED") throw new Error(pdRefusalText(done.result));
    res = done.result?.sync || { outcome: done.result?.synced?.up_to_date ? "up_to_date" : "fast_forward", integration_commit: done.result?.synced?.commit, old_commit: done.result?.old_commit };
  }
  if (res.outcome === "verifying") {
    onStep(syncOutcomeText(started.kind, res, plan));
    const record = await syncWaitVerified(projectId, res.sync_id, onStep);
    if (record?.status === "MERGED") res = { ...res, outcome: "merged", verified: true, integration_commit: record.new_commit || res.integration_commit };
    else if (record) return { ok: false, message: t("sync.done.check_failed", { reason: record.summary || record.status }) };
  }
  return { ok: res.outcome !== "conflict" && res.outcome !== "not_verified", message: syncOutcomeText(started.kind, res, plan), conflict: res.outcome === "conflict" };
}
