/* Topology Studio · F49 timer rules in the project's Settings: list, switch, run now, edit, delete and the add form.
 * Classic script sharing the global scope; load order is set in index.html. Everything shown comes from
 * GET /api/live/projects/{id}/timer-rules (read when the block is drawn and after each action, never on a timer). */

const TIMER_AUTONOMY_LEVELS = ["suggest", "semi", "full"];
const timerRulesState = { projectId: null, data: null, error: null, editing: null, busy: false, loading: false };

function timerLevelLabel(level) {
  return (typeof RUN_AUTONOMY_META !== "undefined" && RUN_AUTONOMY_META[level]?.label) || level;
}

/** "Every day at 09:00", "Every Mon, Wed at 18:30", "Every 6 hours", from the Broker's stored schedule. */
function timerScheduleText(schedule) {
  if (!schedule) return "";
  if (schedule.kind === "hours") return t("timer.sched.hours", { n: schedule.every });
  if (schedule.kind === "weekly") {
    const days = (schedule.days || []).map((d) => t(`timer.day.${d}`)).join(t("timer.daySep"));
    return t("timer.sched.weekly", { days, time: schedule.time });
  }
  return t("timer.sched.daily", { time: schedule.time });
}

/** The latest fire in plain words: what it did and, once its run finished, how that went. */
function timerLastText(rule) {
  const fire = (rule.recent_fires || [])[0];
  if (!fire) return t("timer.lastNone");
  const parts = [t(`timer.outcome.${fire.outcome}`)];
  if (fire.run_result) parts.push(t(`timer.result.${fire.run_result}`));
  return t("timer.last", { outcome: parts.join(" · ") });
}

/** One line for the project's first screen: how many rules are on and when the next one fires. */
function timerRowText(projectId) {
  if (!appState.live.connected) return t("brainChat.statusDisconnected");
  if (timerRulesState.projectId !== projectId || (!timerRulesState.data && !timerRulesState.error)) return t("timer.loading");
  if (!timerRulesState.data) return t("timer.loadFailed", { reason: timerRulesState.error });
  const rules = timerRulesState.data.rules || [];
  if (!rules.length) return t("timer.rowNone");
  const on = rules.filter((rule) => rule.enabled && rule.next_fire_at)
    .sort((a, b) => Date.parse(a.next_fire_at) - Date.parse(b.next_fire_at));
  return on.length ? t("timer.rowNext", { count: on.length, time: on[0].next_fire_local.replace(`${new Date().getFullYear()}-`, "") }) : t("timer.rowAllOff", { count: rules.length });
}

function timerRuleRowHtml(rule, { disabled }) {
  const stopped = !rule.enabled && rule.disabled_reason === "failure_limit";
  const next = rule.enabled ? t("timer.next", { time: rule.next_fire_local || "" }) : t("timer.off");
  const failures = rule.consecutive_failures > 0 && !stopped
    ? `<span class="timer-rule-failures">${esc(t("timer.failures", { count: rule.consecutive_failures, limit: rule.failure_limit }))}</span>`
    : "";
  const off = disabled ? "disabled" : "";
  return `
    <li class="timer-rule${rule.enabled ? "" : " is-off"}" data-rule-id="${esc(rule.rule_id)}">
      <div class="timer-rule-head">
        <label class="timer-rule-switch" title="${esc(t("timer.enabled"))}">
          <input type="checkbox" role="switch" data-act="toggle" ${rule.enabled ? "checked" : ""} ${off} aria-label="${esc(t("timer.enabled"))}" />
        </label>
        <span class="timer-rule-name">${esc(rule.name)}</span>
        <span class="timer-rule-level">${esc(timerLevelLabel(rule.autonomy))}</span>
      </div>
      <div class="muted text-xs timer-rule-meta">${esc(timerScheduleText(rule.schedule))} · ${esc(next)}</div>
      <div class="text-xs timer-rule-last">${esc(timerLastText(rule))}${failures ? ` · ${failures}` : ""}</div>
      ${stopped ? `<div class="text-xs timer-rule-stopped" role="status">${esc(t("timer.stoppedByLimit", { count: rule.consecutive_failures }))}</div>` : ""}
      <div class="timer-rule-actions">
        <button type="button" class="btn btn-secondary btn-xs" data-act="run" ${off}>${esc(t("timer.runNow"))}</button>
        <button type="button" class="btn btn-secondary btn-xs" data-act="edit" ${off}>${esc(t("timer.edit"))}</button>
        <button type="button" class="btn btn-secondary btn-xs" data-act="delete" ${off}>${esc(t("timer.delete"))}</button>
      </div>
    </li>`;
}

/** The add / edit form, filled from `rule` (null: a new rule with the defaults: daily 09:00, suggest, 3). */
function timerRuleFormHtml(rule) {
  const schedule = rule?.schedule || { kind: "daily", time: "09:00" };
  const days = new Set(schedule.days || [1, 2, 3, 4, 5]);
  const level = rule?.autonomy || "suggest";
  return `
    <form class="timer-rule-form" data-rule-id="${esc(rule?.rule_id || "")}" novalidate>
      <label class="form-label">${esc(t("timer.field.name"))}
        <input class="input" name="name" maxlength="80" value="${esc(rule?.name || "")}" placeholder="${esc(t("timer.field.namePlaceholder"))}" /></label>
      <div class="form-label">${esc(t("timer.field.schedule"))}</div>
      <div class="timer-schedule-row">
        <select class="select" name="kind" aria-label="${esc(t("timer.field.schedule"))}">
          ${["daily", "weekly", "hours"].map((kind) => `<option value="${kind}" ${schedule.kind === kind ? "selected" : ""}>${esc(t(`timer.kind.${kind}`))}</option>`).join("")}
        </select>
        <input class="input timer-time" type="time" name="time" value="${esc(schedule.time || "09:00")}" aria-label="${esc(t("timer.field.time"))}" ${schedule.kind === "hours" ? "hidden" : ""} />
        <input class="input timer-every" type="number" name="every" min="1" max="168" step="1" value="${esc(String(schedule.every || 6))}" aria-label="${esc(t("timer.field.every"))}" ${schedule.kind === "hours" ? "" : "hidden"} />
      </div>
      <fieldset class="timer-days" ${schedule.kind === "weekly" ? "" : "hidden"}>
        <legend class="muted text-xs">${esc(t("timer.field.days"))}</legend>
        ${[1, 2, 3, 4, 5, 6, 7].map((d) => `<label class="timer-day"><input type="checkbox" name="day" value="${d}" ${days.has(d) ? "checked" : ""} />${esc(t(`timer.day.${d}`))}</label>`).join("")}
      </fieldset>
      <label class="form-label">${esc(t("timer.field.goal"))}
        <textarea class="textarea" name="goal" maxlength="4000" placeholder="${esc(t("timer.field.goalPlaceholder"))}">${esc(rule?.goal || "")}</textarea></label>
      <div class="form-row timer-form-row">
        <label class="form-label">${esc(t("timer.field.level"))}
          <select class="select" name="autonomy">
            ${TIMER_AUTONOMY_LEVELS.map((value) => `<option value="${value}" ${level === value ? "selected" : ""}>${esc(timerLevelLabel(value))}</option>`).join("")}
          </select></label>
        <label class="form-label">${esc(t("timer.field.failureLimit"))}
          <input class="input" type="number" name="failure_limit" min="1" max="20" step="1" value="${esc(String(rule?.failure_limit ?? 3))}" /></label>
      </div>
      <div class="text-xs post-merge-error" role="alert"></div>
      <div class="timer-rule-actions">
        <button type="submit" class="btn btn-primary btn-xs">${esc(t("timer.save"))}</button>
        <button type="button" class="btn btn-secondary btn-xs" data-act="cancel">${esc(t("timer.cancel"))}</button>
      </div>
    </form>`;
}

/** The whole block, from what the Broker said. Pure, so the tests can read every state. */
function timerRulesBlockHtml(state, { connected = true } = {}) {
  const data = state?.data;
  const rules = data?.rules || [];
  const editing = state?.editing || null;
  let body;
  if (!connected) body = `<div class="muted text-xs" role="status">${esc(t("brainChat.statusDisconnected"))}</div>`;
  else if (state?.error) body = `<div class="text-xs post-merge-error" role="alert">${esc(t("timer.loadFailed", { reason: state.error }))}</div>`;
  else if (!data) body = `<div class="muted text-xs" role="status">${esc(t("timer.loading"))}</div>`;
  else {
    const disabled = Boolean(state.busy || editing);
    const list = rules.length
      ? `<ul class="timer-rule-list">${rules.map((rule) => (editing === rule.rule_id ? `<li class="timer-rule is-editing">${timerRuleFormHtml(rule)}</li>` : timerRuleRowHtml(rule, { disabled }))).join("")}</ul>`
      : (editing === "new" ? "" : `<div class="muted text-xs">${esc(t("timer.empty"))}</div>`);
    const adding = editing === "new" ? timerRuleFormHtml(null)
      : `<button type="button" class="btn btn-secondary btn-xs" data-act="add" ${disabled ? "disabled" : ""}>${esc(t("timer.add"))}</button>`;
    body = `${list}${adding}<div class="muted text-xs timer-zone">${esc(t("timer.zone", { zone: data.time_zone || "" }))}</div>`;
  }
  return `
    <div id="timer-rules" class="info-card timer-rules" data-project-id="${esc(state?.projectId || "")}">
      <div class="form-label">${esc(t("timer.title"))}</div>
      <div class="muted text-xs" style="margin:-2px 0 6px">${esc(t("timer.desc"))}</div>
      ${body}
    </div>`;
}

/** What the form asks for, as the Broker takes it, or an error key. */
function timerRuleFormBody(form) {
  const field = (name) => form.elements.namedItem(name);
  const name = field("name").value.trim();
  const goal = field("goal").value.trim();
  const kind = field("kind").value;
  if (!name) return { error: "timer.needName" };
  if (!goal) return { error: "timer.needGoal" };
  let schedule;
  if (kind === "hours") {
    const every = Number(field("every").value);
    if (!Number.isInteger(every) || every < 1 || every > 168) return { error: "timer.needEvery" };
    schedule = { kind, every };
  } else {
    const time = field("time").value;
    if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(time)) return { error: "timer.needTime" };
    schedule = { kind, time };
    if (kind === "weekly") {
      const days = [...form.querySelectorAll('input[name="day"]:checked')].map((box) => Number(box.value));
      if (!days.length) return { error: "timer.needDays" };
      schedule.days = days;
    }
  }
  const limit = Number(field("failure_limit").value);
  if (!Number.isInteger(limit) || limit < 1 || limit > 20) return { error: "timer.needLimit" };
  return { body: { name, goal, schedule, autonomy: field("autonomy").value, failure_limit: limit } };
}

async function refreshTimerRules(projectId) {
  timerRulesState.loading = true;
  try {
    const data = await apiFetch(`/api/live/projects/${encodeURIComponent(projectId)}/timer-rules`, { cache: "no-store" });
    if (timerRulesState.projectId !== projectId) return;
    timerRulesState.data = data;
    timerRulesState.error = null;
  } catch (err) {
    if (timerRulesState.projectId !== projectId) return;
    timerRulesState.error = err.message;
  } finally {
    if (timerRulesState.projectId === projectId) timerRulesState.loading = false;
  }
  drawTimerRules();
}

/** A rule fired, switched itself off, or a run it opened ended: re-read the open block (an open form stays). */
function refreshOpenTimerRules() {
  const slot = document.getElementById("timer-rules-settings");
  if (!slot || !timerRulesState.projectId || slot.dataset.projectId !== timerRulesState.projectId) return;
  if (timerRulesState.editing || !appState.live.connected) return;
  refreshTimerRules(timerRulesState.projectId);
}

function drawTimerRules() {
  const slot = document.getElementById("timer-rules-settings");
  if (!slot || slot.dataset.projectId !== timerRulesState.projectId) return;
  const row = document.getElementById("project-timer-row");
  if (row) row.textContent = timerRowText(timerRulesState.projectId);
  slot.innerHTML = timerRulesBlockHtml(timerRulesState, { connected: Boolean(appState.live.connected) });
}

async function timerRuleAction(fn, { reload = true } = {}) {
  if (timerRulesState.busy) return;
  timerRulesState.busy = true;
  drawTimerRules();
  try {
    await fn();
  } catch (err) {
    showToast(t("timer.actionFailed", { message: err.message }), "error");
  } finally {
    timerRulesState.busy = false;
    if (reload) await refreshTimerRules(timerRulesState.projectId);
    else drawTimerRules();
  }
}

/** Draw the block into its slot in the project's Settings and wire it. A redraw of the same project keeps an
 *  open form (live updates redraw the inspector); opening another project reads its rules. */
function renderTimerRules(slot, projectId, previousBlock) {
  if (!slot) return;
  slot.dataset.projectId = projectId;
  if (timerRulesState.projectId !== projectId) {
    Object.assign(timerRulesState, { projectId, data: null, error: null, editing: null, busy: false, loading: false });
  }
  // Read when the inspector opens on the project (a redraw of the open one reuses the answer), and once the
  // Broker is reachable again after a block was drawn without it.
  const reopened = previousBlock?.dataset.projectId !== projectId;
  if (projectId && appState.live.connected && !timerRulesState.loading
      && (reopened || (!timerRulesState.data && !timerRulesState.editing))) {
    if (reopened && !timerRulesState.editing) timerRulesState.error = null;
    refreshTimerRules(projectId);
  }
  // A form being filled in survives the inspector's redraw with what was typed.
  if (previousBlock?.dataset.projectId === projectId && timerRulesState.editing && previousBlock.querySelector("form")) {
    slot.append(previousBlock);
  } else {
    drawTimerRules();
  }
  if (slot.dataset.timerBound) return;
  slot.dataset.timerBound = "1";
  const base = "/api/live/timer-rules/";
  slot.addEventListener("change", (event) => {
    const target = event.target;
    if (target.dataset?.act === "toggle") {
      const ruleId = target.closest("[data-rule-id]")?.dataset.ruleId;
      timerRuleAction(() => apiFetch(`${base}${encodeURIComponent(ruleId)}/${target.checked ? "enable" : "disable"}`, { method: "POST" }));
    } else if (target.name === "kind") {
      const form = target.closest("form");
      form.querySelector(".timer-time").hidden = target.value === "hours";
      form.querySelector(".timer-every").hidden = target.value !== "hours";
      form.querySelector(".timer-days").hidden = target.value !== "weekly";
    }
  });
  slot.addEventListener("click", (event) => {
    const button = event.target.closest?.("button[data-act]");
    if (!button || button.disabled) return;
    const act = button.dataset.act;
    const ruleId = button.closest("[data-rule-id]")?.dataset.ruleId || "";
    const rule = (timerRulesState.data?.rules || []).find((item) => item.rule_id === ruleId);
    if (act === "add") {
      timerRulesState.editing = "new";
      drawTimerRules();
    } else if (act === "edit") {
      timerRulesState.editing = ruleId;
      drawTimerRules();
    } else if (act === "cancel") {
      timerRulesState.editing = null;
      drawTimerRules();
    } else if (act === "delete" && rule) {
      if (!confirm(t("timer.deleteConfirm", { name: rule.name }))) return;
      timerRuleAction(async () => {
        await apiFetch(`${base}${encodeURIComponent(ruleId)}`, { method: "DELETE" });
        showToast(t("timer.deleted"), "success");
      });
    } else if (act === "run") {
      timerRuleAction(async () => {
        const result = await apiFetch(`${base}${encodeURIComponent(ruleId)}/run-now`, { method: "POST" });
        const outcome = result?.fire?.outcome || "error";
        showToast(t("timer.ranNow", { outcome: t(`timer.outcome.${outcome}`) }), outcome === "started" ? "success" : "warn");
        if (outcome === "started" && typeof syncChatData === "function") syncChatData({ force: true });
      });
    }
  });
  slot.addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.target;
    const parsed = timerRuleFormBody(form);
    const error = form.querySelector(".post-merge-error");
    if (parsed.error) {
      error.textContent = t(parsed.error);
      return;
    }
    const ruleId = form.dataset.ruleId;
    if (form.dataset.saving) return;
    form.dataset.saving = "true";
    error.textContent = "";
    const save = ruleId
      ? apiFetch(`${base}${encodeURIComponent(ruleId)}`, { method: "PATCH", body: JSON.stringify(parsed.body) })
      : apiFetch(`/api/live/projects/${encodeURIComponent(timerRulesState.projectId)}/timer-rules`, {
        method: "POST", body: JSON.stringify(parsed.body),
      });
    save.then(async () => {
      timerRulesState.editing = null;
      showToast(t("timer.saved"), "success");
      await refreshTimerRules(timerRulesState.projectId);
    }, (err) => {
      error.textContent = err.message; // the form keeps what was typed
    }).finally(() => { delete form.dataset.saving; });
  });
}
