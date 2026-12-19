/* Topology Studio · Verification command editor helpers for project defaults, task dispatch, retry & continue. Classic script sharing the global scope; load order is set in index.html. */

function getLiveProjectDefaultVerificationCommands(projectId) {
  const project = (appState.live.projects || []).find((p) => p.project_id === projectId);
  const cmds = project?.config?.default_verification_commands;
  return Array.isArray(cmds) ? cmds : [];
}

function getLiveProjectDefaultTaskTimeoutSec(projectId) {
  const project = (appState.live.projects || []).find((p) => p.project_id === projectId);
  const raw = project?.config?.guardrails?.default_task_timeout_sec;
  const num = Number(raw);
  return Number.isInteger(num) && num >= 60 && num <= 7200 ? num : null;
}

function formatTaskTimeoutLabel(timeoutSec) {
  const num = Number(timeoutSec);
  if (!Number.isFinite(num) || num <= 0) return "";
  if (num % 60 === 0) return t("liveTask.timeoutMinSec", { min: num / 60, sec: num });
  return t("liveTask.timeoutSec", { sec: num });
}

function parseTaskExecutionTimeoutMin(rawValue) {
  const text = String(rawValue ?? "").trim();
  if (!text) return { timeoutSec: null, error: "" };
  const num = Number(text);
  if (!Number.isFinite(num) || !Number.isInteger(num) || num < 1 || num > 120) {
    return { timeoutSec: null, error: t("liveTask.timeoutRangeErr") };
  }
  return { timeoutSec: num * 60, error: "" };
}

function hasCommandLineBreak(rawCmd) {
  return /[\r\n]/.test(String(rawCmd ?? ""));
}

function validateVerificationCommandsList(commands) {
  if (!Array.isArray(commands)) return "";
  for (const command of commands) {
    if (hasCommandLineBreak(command?.cmd)) {
      return t("liveTask.cmdMultilineErr");
    }
  }
  return "";
}

function verificationCommandRowHtml(command = {}, index = "", { required = false, defaultTimeout = 300 } = {}) {
  const reqAttr = required ? "required" : "";
  const shellChecked = command.shell === true ? "checked" : "";
  return `<div class="post-merge-command" data-command-index="${index}">
    <label>${esc(t("inspCard.cmdName"))}<input class="input" name="name" ${reqAttr} maxlength="64" placeholder="${esc(t("liveTask.cmdNamePlaceholder"))}" value="${esc(command.name || "")}" /></label>
    <label>${esc(t("inspCard.cmdCommand"))}<textarea class="textarea" name="cmd" ${reqAttr} rows="2" placeholder="${esc(t("liveTask.cmdPlaceholder"))}">${esc(command.cmd || "")}</textarea></label>
    <label>${esc(t("inspCard.cmdTimeout"))}<input class="input" name="timeout_sec" type="number" min="5" max="1800" placeholder="${esc(String(defaultTimeout))}"
      value="${esc(command.timeout_sec ?? "")}" /></label>
    <label class="checkbox-label"><input type="checkbox" name="shell" ${shellChecked} /><span>${esc(t("liveTask.cmdShellLabel"))}</span></label>
    <button type="button" class="btn btn-secondary btn-xs" data-remove-command>${esc(t("inspCard.cmdRemove"))}</button>
  </div>`;
}

function collectVerificationCommands(listEl, originalCommands = []) {
  const rows = [...(listEl?.children || [])].filter((el) => el.classList.contains("post-merge-command"));
  const commands = [];
  for (const row of rows) {
    const name = row.querySelector("[name=name]")?.value?.trim() || "";
    const rawCmd = String(row.querySelector("[name=cmd]")?.value ?? "");
    const cmd = rawCmd.trim();
    const timeoutEl = row.querySelector("[name=timeout_sec]");
    const timeoutVal = timeoutEl?.value?.trim() || "";
    const shellEl = row.querySelector("[name=shell]");
    const origIdx = row.dataset.commandIndex !== "" && row.dataset.commandIndex !== undefined
      ? Number(row.dataset.commandIndex)
      : -1;
    const base = origIdx >= 0 && originalCommands[origIdx] ? originalCommands[origIdx] : {};
    const useShell = shellEl ? Boolean(shellEl.checked) : base.shell === true;
    if (hasCommandLineBreak(rawCmd)) {
      return { commands: null, error: t("liveTask.cmdMultilineErr") };
    }
    if (!name && !cmd && !timeoutVal && !useShell) continue;
    if (!name || !cmd) {
      return { commands: null, error: t("liveTask.cmdRequiredErr") };
    }
    const command = { required: typeof base.required === "boolean" ? base.required : true };
    if (base.cwd_relative) command.cwd_relative = base.cwd_relative;
    if (useShell) command.shell = true;
    command.name = name;
    command.cmd = cmd;
    if (timeoutVal) {
      const num = Number(timeoutVal);
      if (!Number.isInteger(num) || num < 5 || num > 1800) {
        return { commands: null, error: t("liveTask.cmdTimeoutRangeErr") };
      }
      command.timeout_sec = num;
    }
    commands.push(command);
  }
  return { commands, error: "" };
}

function buildVerificationSpecPatch(listEl, baseVerification) {
  const originalCommands = Array.isArray(baseVerification?.commands) ? baseVerification.commands : [];
  const { commands, error } = collectVerificationCommands(listEl, originalCommands);
  if (error) return { specPatch: null, error };
  const verification = {
    commands,
    require_clean_git_diff: Boolean(baseVerification?.require_clean_git_diff),
  };
  if (typeof baseVerification?.max_diff_lines_override === "number") {
    verification.max_diff_lines_override = baseVerification.max_diff_lines_override;
  }
  return { specPatch: { verification }, error: "" };
}

function bindVerificationCommandList(containerEl, { onDirty, required = false, defaultTimeout = 300 } = {}) {
  if (!containerEl) return;
  const listEl = containerEl.querySelector("[data-verify-cmd-list]");
  if (!listEl) return;
  const markDirty = () => {
    containerEl.dataset.dirty = "true";
    if (onDirty) onDirty();
  };
  containerEl.addEventListener("input", markDirty);
  containerEl.addEventListener("change", markDirty);
  containerEl.addEventListener("click", (event) => {
    if (event.target.matches("[data-add-command]")) {
      listEl.insertAdjacentHTML("beforeend", verificationCommandRowHtml({}, "", { required, defaultTimeout }));
      markDirty();
    } else if (event.target.matches("[data-remove-command]")) {
      event.target.closest(".post-merge-command")?.remove();
      markDirty();
    }
  });
}
