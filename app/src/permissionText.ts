// The four permission levels in words: what each allows, what an agent's computer cannot hold, and what a click agrees to. No React.
import { T } from "./i18n";
import type { Action, AgentPermission, InboxItem, Level, TaskDetail, TaskPermission } from "./types";

export const LEVELS: Level[] = ["read", "edit", "edit_net", "full"];
const NAMES: Record<Level, [string, string]> = {
  read: ["只读", "Read only"], edit: ["改代码", "Change code"], edit_net: ["改代码并联网", "Change code, with network"], full: ["完全放开", "No limits"],
};
const ALLOWS: Record<Level, [string, string]> = {
  read: ["只能看，改不了任何文件。适合审查和分析。", "Looks at everything, changes no file. For reviews and analysis."],
  edit: ["只能改这个项目里的文件，它跑的命令不能联网。", "Changes files in the project only. The commands it runs have no network."],
  edit_net: ["只能改这个项目里的文件，可以联网装依赖、查资料。", "Changes files in the project only. May use the network to install packages and look things up."],
  full: ["没有限制，能改那台电脑上的任何文件，运行任何命令。", "It can change any file on its computer and run any command."],
};
export const levelName = (level: Level): string => T(...NAMES[level]);
export const levelAllows = (level: Level): string => T(...ALLOWS[level]);
export const above = (level: Level, other: Level): boolean => LEVELS.indexOf(level) > LEVELS.indexOf(other);

/** The level of a task that names none. */
export function defaultLevel(taskType = "", sandboxMode = ""): Level {
  return (sandboxMode ? sandboxMode === "read-only" : ["REVIEW", "VERIFY", "RESEARCH"].includes(taskType.toUpperCase())) ? "read" : "edit_net";
}
/** A task that names no level stays within the agent's ceiling, without asking. Work on code needs `edit` at least: an agent that may only look is asked about. */
export const within = (p: AgentPermission | null, level: Level): Level => (!p || !above(level, p.ceiling) ? level : p.ceiling === "read" ? "edit" : p.ceiling);
/** What a task that is there already gets from this agent without a choice: a level that was named stays, any other stays within the ceiling. */
export function levelOf(task: TaskDetail["task"], p: AgentPermission | null): Level {
  const level = task.permission?.level ?? task.spec.permission_level ?? defaultLevel(task.spec.task_type, task.spec.sandbox_mode);
  return task.spec.permission_level ? level : within(p, level);
}

/** The most an agent may do in a project: its line to the project says whether it may touch the code there, its ceiling how far beyond. Null without a line. */
export const levelHere = (line: string | undefined, ceiling: Level): Level | null => (!line ? null : line === "read-only" ? "read" : ceiling);

/** Whether the agent can run at this level where it is. Nothing is ruled out while no computer reports it. */
export function usable(p: AgentPermission, level: Level): boolean {
  if (level === "full" && p.worker_outdated) return false;
  return !Object.keys(p.gaps).length || level in p.gaps;
}

/** The limits of a level its computer cannot hold and the operator has not accepted. Without limits there are none to miss. */
export const openGaps = (p: AgentPermission, level: Level): string[] =>
  level === "full" ? [] : (p.gaps[level] ?? []).filter((gap) => !(p.accepted[level] ?? []).includes(gap));

/** What it can still do although the level says otherwise. */
export function gapText(level: Level, gaps: string[]): string {
  const one = (gap: string): string => gap === "write" ? level === "read" ? T("它可能会改动文件", "it may still change files") : T("它跑的命令可能写到项目外", "commands it runs may write outside the project")
    : gap === "network" ? T("它跑的命令仍能联网", "commands it runs can still reach the network")
      : T("那台电脑上的 BrainSwat 太旧，会按它自己的设置运行", "BrainSwat on that computer is too old and uses its own settings");
  return gaps.map(one).join(T("；", "; "));
}

/** Under a level in the agent's settings: which limits do not hold there, and whether that will be asked about. */
export function levelNote(p: AgentPermission, level: Level): string {
  if (!usable(p, level)) return p.worker_outdated ? T("那台电脑上的 BrainSwat 太旧，升级后才能用。", "BrainSwat on its computer is too old for this. Upgrade it first.") : T("它在那台电脑上用不了这一档。", "It cannot run at this level on its computer.");
  const gaps = level === "full" ? [] : p.gaps[level] ?? [];
  if (!gaps.length || (p.worker_outdated && gaps.includes("unknown"))) return ""; // an old version is said once, for all levels
  const what = T(`在它的电脑上有限制不起作用：${gapText(level, gaps)}。`, `On its computer not every limit holds: ${gapText(level, gaps)}. `);
  return what + (openGaps(p, level).length ? T("第一次用到时会问你。", "You will be asked the first time.") : T("你已经同意。", "You agreed to this."));
}

/** What the operator accepted for an agent, level by level, in words: each can be taken back. */
export const acceptedLevels = (p: AgentPermission): { level: Level; text: string }[] =>
  LEVELS.flatMap((level) => (p.accepted[level]?.length ? [{ level, text: gapText(level, p.accepted[level]!) }] : []));

/** `agrees`: going on allows or accepts what `note` says, so it needs a click of its own, on a button that says so. */
export interface Sending { note: string; blocked: boolean; agrees: boolean; body: { permission_level?: Level; accept_gaps?: true } }

/** What accepting a limit that does not hold means beyond this task. */
const HOLDS = (who: string) => T(`同意一次，对 ${who} 的所有项目都有效，以后不再问；可以在它的设置里收回。`, `Agreeing once holds for ${who} in every project, and you are not asked again. You can take it back in its settings.`);

/** What handing a task to an agent agrees to, said beside the button, and what goes with the request. `chosen` null means `auto`.
 *  Only what is said there is accepted: without the agent's own answer nothing is, and the task asks when it is its turn. */
export function sending(p: AgentPermission | null, name: string, chosen: Level | null, auto: Level): Sending {
  const level = chosen ?? auto;
  if (!p) return { note: "", blocked: false, agrees: false, body: chosen ? { permission_level: chosen } : {} };
  if (!usable(p, level)) return { note: T(`${name} 在它的电脑上用不了「${levelName(level)}」。换一档，或者换人。`, `${name} cannot run at “${levelName(level)}” on its computer. Choose another level or agent.`), blocked: true, agrees: false, body: {} };
  if (p.looks && level !== "read") return { note: T(`${name} 在这个项目里是「只读」，改不了代码。先在它的卡片上调高权限，或者换人。`, `${name} is at “${levelName("read")}” in this project and cannot change code. Raise its permission on its card first, or choose another agent.`), blocked: true, agrees: false, body: {} };
  const over = above(level, p.ceiling);
  const gaps = openGaps(p, level);
  const note = [
    over && T(`${name} 的上限是「${levelName(p.ceiling)}」。同意就是允许它「${levelName(level)}」，只对这个任务有效。`, `${name} is limited to “${levelName(p.ceiling)}”. Agreeing allows “${levelName(level)}” for this task only.`),
    over && level === "full" && levelAllows("full"),
    gaps.length > 0 && T(`在 ${name} 的电脑上，「${levelName(level)}」有限制不起作用：${gapText(level, gaps)}。`, `On the computer of ${name} not every limit of “${levelName(level)}” holds: ${gapText(level, gaps)}.`) + T("", " ") + HOLDS(name),
  ].filter(Boolean).join(T("", " "));
  return { note, blocked: false, agrees: Boolean(note), body: { ...(chosen || over ? { permission_level: level } : {}), ...(gaps.length ? { accept_gaps: true as const } : {}) } };
}

/* ---------------- a task that waits or stopped ---------------- */

/** What it is about comes first: a card shows only the start of the line. */
export function permissionHeadline(item: InboxItem, title: string): string {
  const wait = item.permission?.waiting;
  if (item.kind !== "permission") return T(`权限不够，停下了：${title}`, `Needs more permission: ${title}`);
  return wait && above(wait.level, wait.ceiling) ? T(`想要「${levelName(wait.level)}」：${title}`, `Asks for “${levelName(wait.level)}”: ${title}`)
    : wait && !answerable(wait) ? T(`现在开始不了：${title}`, `Cannot start now: ${title}`)
      : T(`要你同意才能开始：${title}`, `Needs your OK to start: ${title}`);
}

/** Whether the operator can end the wait by allowing it; else the agent's computer has to change first. */
const answerable = (wait: NonNullable<TaskPermission["waiting"]>): boolean => above(wait.level, wait.ceiling) || (wait.level !== "full" && Boolean(wait.gaps?.length));

/** What Claude Code confines commands with on Linux. Its Worker does not say which part is missing, so this promises nothing. */
export const sandboxHint = (type: string | undefined, host: string | undefined, gaps: string[]): string =>
  type === "claude_code" && /linux|wsl/i.test(host ?? "") && gaps.some((gap) => gap !== "unknown")
    ? T("想让限制起作用，那台电脑上要有 bubblewrap 和 socat：执行 sudo apt install bubblewrap socat，再重启 BrainSwat。之后还问，就是那台电脑不支持。", "For the limits to hold, that computer needs bubblewrap and socat: run sudo apt install bubblewrap socat, then restart BrainSwat. If you are still asked, that computer does not support them.") : "";

/** Why a task waits for the operator, and what allowing it means. */
export function waitingText(wait: NonNullable<TaskPermission["waiting"]>, who: string): string {
  const over = above(wait.level, wait.ceiling);
  const gaps = wait.level === "full" ? [] : wait.gaps ?? [];
  if (!answerable(wait) && wait.reason === "not_supported") return T(`${who} 在它的电脑上用不了「${levelName(wait.level)}」。放弃这个任务，换个 Agent 再派。`, `${who} cannot run at “${levelName(wait.level)}” on its computer. Drop this task and give it to another agent.`);
  if (!answerable(wait)) return T(`${who} 在它的电脑上用不了「${levelName(wait.level)}」。那台电脑上的 BrainSwat 可能太旧，升级后会自动开始。`, `${who} cannot run at “${levelName(wait.level)}” on its computer. BrainSwat there may be too old; the task starts by itself after an upgrade.`);
  return [
    over && T(`${who} 的上限是「${levelName(wait.ceiling)}」，这个任务要「${levelName(wait.level)}」：${levelAllows(wait.level)}允许只对这个任务有效。`, `${who} is limited to “${levelName(wait.ceiling)}”; this task asks for “${levelName(wait.level)}”: ${levelAllows(wait.level)} Allowing it is for this task only.`),
    gaps.length > 0 && T(`在 ${who} 的电脑上，「${levelName(wait.level)}」有限制不起作用：${gapText(wait.level, gaps)}。`, `On the computer of ${who} not every limit of “${levelName(wait.level)}” holds: ${gapText(wait.level, gaps)}.`) + T("", " ") + HOLDS(who),
  ].filter(Boolean).join(T("", " "));
}

/** Why it stopped, in the agent's own words, what more permission changes, and which limits (`gaps`) allowing it accepts as not held. */
export function needsText(needs: NonNullable<TaskPermission["needs"]>, who: string, ceiling?: Level, gaps: string[] = []): string {
  const reason = needs.reason.trim();
  return [
    reason && T(`${who} 说：「${reason}」`, `${who} says: “${reason}”`),
    T(`它需要「${levelName(needs.level)}」：${levelAllows(needs.level)}允许后从停下的地方接着做，写好的代码都在。`, `It needs “${levelName(needs.level)}”: ${levelAllows(needs.level)} Once allowed it goes on from where it stopped, with the code it has written.`),
    ceiling && above(needs.level, ceiling) && T(`这超过了它的上限「${levelName(ceiling)}」，只对这个任务有效。`, `That is above its limit, “${levelName(ceiling)}”, and holds for this task only.`),
    gaps.length > 0 && T(`在 ${who} 的电脑上，「${levelName(needs.level)}」有限制不起作用：${gapText(needs.level, gaps)}。`, `On the computer of ${who} not every limit of “${levelName(needs.level)}” holds: ${gapText(needs.level, gaps)}.`) + T("", " ") + HOLDS(who),
  ].filter(Boolean).join("\n");
}

/** Whether a button lets an agent do more, or accepts that a limit does not hold: what that is has to be read first. */
export const givesMore = (action: Action): boolean => (action.path.endsWith("/permission") && action.body?.decision === "allow") || (action.path.endsWith("/retry") && Boolean(action.body?.permission_level));

/** The words on a button that settles a permission, by what it does; null for any other button. */
export function permissionLabel(action: Action, item: InboxItem): string | null {
  const wait = item.permission?.waiting;
  if (action.path.endsWith("/permission")) {
    if (action.body?.decision === "lower") return wait ? T(`按「${levelName(wait.ceiling)}」做`, `Do it with “${levelName(wait.ceiling)}”`) : T("按上限做", "Stay within its limit");
    return T("允许", "Allow");
  }
  return action.path.endsWith("/retry") && action.body?.permission_level ? T("允许并接着做", "Allow and go on") : null;
}

/** What a task runs or ran with, for its details. */
export function ranText(p: TaskPermission): string {
  const { ran } = p;
  if (!ran) return T(`权限「${levelName(p.level)}」：${levelAllows(p.level)}`, `Permission “${levelName(p.level)}”: ${levelAllows(p.level)}`);
  if (ran.not_applied) return T("那台电脑上的 BrainSwat 太旧，没有按选定的权限运行，用的是它自己的设置。", "BrainSwat on that computer is too old: it did not run with the chosen permission but with its own settings.");
  const gaps = ran.level === "full" ? [] : ran.gaps ?? [];
  return T(`按「${levelName(ran.level)}」运行。`, `Ran with “${levelName(ran.level)}”. `) + (gaps.length ? T(`有限制没起作用：${gapText(ran.level, gaps)}。`, `Not every limit held: ${gapText(ran.level, gaps)}.`) : levelAllows(ran.level))
    + (p.level !== ran.level ? T(`接下来按「${levelName(p.level)}」。`, ` Next: “${levelName(p.level)}”.`) : "");
}

/** Where a task stands when that is about permission, instead of its plain status. */
export function permissionStatus(task: { status: string; permission?: TaskPermission }): string | null {
  if (task.status === "QUEUED" && task.permission?.waiting) return answerable(task.permission.waiting) ? T("等你允许", "Waits for your permission") : T("现在开始不了", "Cannot start now");
  return task.status === "NEEDS_DECISION" && task.permission?.needs ? T("权限不够，停下了", "Stopped, needs more permission") : null;
}
