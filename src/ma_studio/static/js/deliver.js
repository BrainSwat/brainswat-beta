/* Topology Studio · the one "Deliver" action of the run-finished card and the project inspector. Classic script sharing the global scope; load order is set in index.html. */

/*
 * B135: one "Deliver" action. The Broker decides what it does from the project's recorded source
 * (GET /api/live/projects/{id}/delivery): open a pull request on the upstream, land on the source repository's main
 * branch, write the files back to a plain folder, or take them back to the node they came from. The button says that
 * sentence on hover, asks once with the same sentence, and calls the existing route of that kind.
 */
const deliveryPlans = new Map(); // `${projectId}|${runId}` -> { plan, loading }

function deliveryKey(projectId, runId) {
  return `${projectId}|${runId || ""}`;
}

/** Read the delivery descriptor (never polled: on opening, and again after a delivery). Calls `onLoaded` once read. */
async function loadDeliveryPlan(projectId, runId, onLoaded = () => {}) {
  const key = deliveryKey(projectId, runId);
  const entry = deliveryPlans.get(key) || {};
  entry.loading = true;
  deliveryPlans.set(key, entry);
  const q = runId ? `?run_id=${encodeURIComponent(runId)}` : "";
  try {
    entry.plan = await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/delivery${q}`, { cache: "no-store" });
  } catch (err) {
    entry.plan = { kind: null, available: false, reason: err.message, reason_code: null, details: {} };
  } finally {
    entry.loading = false;
    entry.at = Date.now();
  }
  onLoaded(entry.plan);
  return entry.plan;
}

/** The plan read for this project and run, or null; reads it again when it was never read or what was read is
 * older than `maxAgeMs` (a redraw, never a timer, asks). */
function deliveryPlanFor(projectId, runId, onLoaded, maxAgeMs = 15000) {
  const entry = deliveryPlans.get(deliveryKey(projectId, runId));
  if (!entry || (!entry.loading && Date.now() - (entry.at || 0) > maxAgeMs)) loadDeliveryPlan(projectId, runId, onLoaded);
  return entry?.plan || null;
}

/** Whether this delivery plan's pull request already holds the run's latest result. Pure. */
function deliveryPrUpToDate(plan) {
  return Boolean(plan && plan.available && plan.kind === "pull_request" && plan.details?.pull_request?.up_to_date);
}

/** The https URL of an up-to-date pull request, or null. Pure. */
function deliveryPrLinkUrl(plan) {
  if (!deliveryPrUpToDate(plan)) return null;
  const url = String(plan.details?.pull_request?.pr_url || "");
  return /^https:\/\//.test(url) ? url : null;
}

/** Whether `deliverButtonHtml` renders this plan and ahead count as a PR link rather than a Deliver button. Pure. */
function deliverIsPrLink(plan, ahead = null) {
  return ahead !== 0 && Boolean(deliveryPrLinkUrl(plan));
}

/** What a click does, in one plain sentence with the real names; when it cannot, why. Pure. */
function deliverySentence(plan) {
  if (!plan) return t("deliver.loading");
  const d = plan.details || {};
  if (!plan.available) {
    // Known reasons in the operator's language with the real names; any other in the Broker's own words.
    const key = plan.reason_code ? `deliver.why.${plan.reason_code}` : "";
    const text = key ? t(key, { ...d }) : "";
    return t("deliver.cannot", { reason: text && text !== key ? text : plan.reason || t("deliver.why.unknown") });
  }
  if (plan.kind === "pull_request") {
    if (d.pull_request?.up_to_date) {
      return t("deliver.does.pull_request_up_to_date", { number: d.pull_request.pr_number ?? "" });
    }
    // Asking again for a run whose pull request is open pushes the run's result to the same branch and updates it.
    const open = d.pull_request?.status === "OPENED" && d.pull_request.pr_number;
    return t(open ? "deliver.does.pull_request_update" : "deliver.does.pull_request", {
      host: d.host === "github.com" ? "GitHub" : d.host || "GitHub", repository: d.repository, head: d.head, base: d.base,
      number: open ? d.pull_request.pr_number : "",
    });
  }
  if (plan.kind === "land") return t("deliver.does.land", { path: d.path, branch: d.branch });
  if (plan.kind === "write_back") return t("deliver.does.write_back", { path: d.path });
  if (plan.kind === "node_export") {
    return t(d.is_git ? "deliver.does.node_export_git" : "deliver.does.node_export_dir", { node: d.node_id, path: d.path, branch: d.branch });
  }
  return plan.reason || "";
}

/* B136: Deliver ↑ and Sync ↓ (sync.js) are drawn alike: an arrow, the label, a count when one is known. */
/** Inline arrows, drawn with currentColor so they follow the button's text in both themes. Pure. */
function syncArrowSvg(direction) {
  const path = direction === "up" ? "M12 19V5M5 12l7-7 7 7" : "M12 5v14M5 12l7 7 7-7";
  return `<svg class="sync-arrow" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${path}"/></svg>`;
}

/** A button with its arrow, its count and its sentence on hover and focus; a disabled one also says why in a line of
 *  its own for touch screens. Pure. */
function arrowButtonHtml({ direction, label, count, sentence, disabled, loading, attrs = "", cls = "btn-primary", size = "btn-sm", tipId, showWhy }) {
  const badge = Number.isFinite(count) ? `<span class="sync-count" aria-hidden="true">${esc(String(count))}</span>` : "";
  const why = showWhy ? `<span class="deliver-why muted text-xs">${esc(sentence)}</span>` : "";
  return `<span class="deliver-wrap"><button type="button" class="btn ${cls} ${size} sync-btn" ${attrs}${loading ? ' data-loading="1"' : ""} aria-label="${esc(label + (Number.isFinite(count) ? ` ${count}` : ""))}" aria-describedby="${esc(tipId)}"${disabled ? " disabled" : ""}>${syncArrowSvg(direction)}<span class="sync-label">${esc(label)}</span>${badge}</button><span class="deliver-tip" role="tooltip" id="${esc(tipId)}">${esc(sentence)}</span></span>${why}`;
}

/** The Deliver button. `ahead` (from the sync plan, integration commits the destination lacks) shows as its count; 0
 *  disables it with the reason. The run-finished card passes none: its run is what it delivers. Pure. */
function deliverButtonHtml(plan, { attrs = "", cls = "btn-primary", size = "btn-xs", tipId, readOnly = false, ahead = null } = {}) {
  const nothing = plan && plan.available && ahead === 0;
  if (nothing) {
    return arrowButtonHtml({
      direction: "up", label: t("deliver.btn"), count: 0,
      sentence: t("deliver.cannot", { reason: t("deliver.why.nothing_ahead") }),
      disabled: true, loading: false, attrs, cls, size, tipId, showWhy: false,
    });
  }
  if (deliveryPrUpToDate(plan)) {
    const pr = plan.details.pull_request;
    const sentence = deliverySentence(plan);
    const prUrl = deliveryPrLinkUrl(plan);
    if (prUrl) {
      const label = t("chat.action.viewPr", { number: pr.pr_number ?? "" });
      return `<span class="deliver-wrap"><a class="btn ${cls} ${size} sync-btn" href="${esc(prUrl)}" target="_blank" rel="noopener noreferrer"${attrs ? ` ${attrs}` : ""} aria-describedby="${esc(tipId)}">${esc(label)}</a><span class="deliver-tip" role="tooltip" id="${esc(tipId)}">${esc(sentence)}</span></span>`;
    }
    return arrowButtonHtml({
      direction: "up", label: t("deliver.btn"), count: Number.isFinite(ahead) ? ahead : null, sentence,
      disabled: true, loading: false, attrs, cls, size, tipId, showWhy: false,
    });
  }
  const sentence = deliverySentence(plan);
  return arrowButtonHtml({
    direction: "up", label: t("deliver.btn"), count: Number.isFinite(ahead) ? ahead : null, sentence,
    disabled: !plan || !plan.available || readOnly, loading: !plan, attrs, cls, size, tipId,
    showWhy: Boolean(plan && !plan.available),
  });
}

/** The pull request's page once it is open, its state while it is being opened. Pure. */
function deliveryPrStatusHtml(pr) {
  if (pr?.status === "OPENED" && /^https:\/\//.test(String(pr.pr_url || ""))) {
    return `<a class="btn btn-secondary btn-xs" href="${esc(pr.pr_url)}" target="_blank" rel="noopener noreferrer">${esc(t("chat.action.viewPr", { number: pr.pr_number }))}</a>`;
  }
  if (pr?.status === "PENDING" || pr?.status === "PUBLISHING") return `<span class="chat-pr-status muted text-xs">${esc(t("chat.prPublishing"))}</span>`;
  return "";
}

/**
 * Deliver: read the plan again (the state may have moved since the button was drawn), confirm with its sentence, call
 * the route of its kind and wait for the outcome. Resolves to { ok, message, url } or null when not confirmed; a
 * refusal rejects with the Broker's reason.
 */
async function runDelivery(projectId, runId, onStep = () => {}) {
  const plan = await loadDeliveryPlan(projectId, runId);
  const sentence = deliverySentence(plan);
  if (!plan.available) throw new Error(sentence);
  const d = plan.details || {};
  if (deliveryPrUpToDate(plan)) {
    return { ok: true, message: sentence, url: deliveryPrLinkUrl(plan) };
  }
  const note = plan.kind === "land" ? `\n\n${t("deliver.note.land", { branch: d.branch })}`
    : plan.kind === "write_back" || (plan.kind === "node_export" && !d.is_git) ? `\n\n${t("deliver.note.files")}` : "";
  if (!confirm(t("deliver.confirm", { does: sentence }) + note)) return null;
  const pid = encodeURIComponent(projectId);
  if (plan.kind === "pull_request") {
    const url = `/api/live/runs/${encodeURIComponent(plan.run_id)}/pull-request`;
    let pr = await apiFetch(url, { method: "POST" });
    for (let i = 0; i < 240 && pr && (pr.status === "PENDING" || pr.status === "PUBLISHING"); i += 1) {
      onStep(t("chat.prPublishing"));
      await new Promise((resolve) => setTimeout(resolve, 1500));
      pr = await apiFetch(url, { cache: "no-store" });
    }
    if (pr?.status === "OPENED") return { ok: true, message: t("deliver.done.pull_request", { number: pr.pr_number, url: pr.pr_url || "" }), url: pr.pr_url };
    if (pr?.status === "FAILED") throw new Error(pr.error ? `${prOutcomeText(pr.outcome)}\n${pr.error}` : prOutcomeText(pr.outcome));
    return { ok: true, message: t("chat.prQueued") };
  }
  if (plan.kind === "land") {
    const { landed, res, lines } = await landProjectMain(projectId, d.branch, (step) => onStep(t("inspCard.landInProgress", { branch: d.branch, step })));
    return { ok: landed, message: landed ? lines.join("\n") : t("inspCard.landIncomplete", { branch: d.branch, message: res.message || res.outcome }) };
  }
  if (plan.kind === "write_back") {
    const out = await apiFetch(`/api/live/projects/${pid}/integration/export`, { method: "POST" });
    return { ok: true, message: t("deliver.done.write_back", { path: out.path || d.path, files: out.files ?? 0, deleted: out.deleted ?? 0 }) };
  }
  const diag = await apiFetch(`/api/live/projects/${pid}/integration/export-to-node`, { method: "POST" });
  const done = await pdWaitForOperation(diag.diag_id, () => onStep(t("inspCard.exportingToNode")), () => true);
  if (done.status !== "PASSED") throw new Error(pdRefusalText(done.result));
  const out = done.result?.exported || {};
  return {
    ok: true,
    message: out.source === "git"
      ? t("inspCard.exportedToNodeGit", { node: d.node_id, path: d.path, oldSha: out.old_commit ? String(out.old_commit).slice(0, 8) : t("inspCard.noneNewBranch"), newSha: String(out.new_commit || "").slice(0, 8) })
      : t("inspCard.exportedToNodeDir", { node: d.node_id, path: d.path, files: out.files ?? 0, deleted: out.deleted ?? 0 }),
  };
}
