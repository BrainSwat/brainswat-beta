// What the canvas says about each card, worked out from the Broker's records. No React and no requests here.
import { outOfMoney } from "./balance";
import { envState, inUse } from "./env";
import { RUNNING, openRuns, planning } from "./flow";
import { T, clock } from "./i18n";
import { permissionHeadline } from "./permissionText";
import { isRefused, signInNeed, signedOutText } from "./signIn";
import { PLANNING_SAYS } from "./stages";
import { requestText } from "./tailnetText";
import type { Account, Brain, Entity, InboxItem, Project, QuotaWindow, Run, Snapshot, Task, Worker, MachineNode } from "./types";
import { trouble, troubleNow } from "./workbuddy";

export { OPEN_RUN, RUNNING, openRuns } from "./flow";
export type Tone = "idle" | "run" | "wait" | "ok" | "off";
export interface Line { tone: Tone; text: string; /** The reason, where there is no room for it. */ why?: string }

/** What a window has left now: a reset that has passed filled it again. */
/** "5h", "weekly", "Gemini weekly", "300m" as the agents report them, in words. */
export const windowName = (name: string): string => name.replace(/\b(\d+)h$/, (_, n) => T(`${n} 小时`, `${n} hours`)).replace(/\b(\d+)m$/, (_, n) => T(`${n} 分钟`, `${n} minutes`)).replace(/\bweekly$/, T("每周", "weekly"));
export function leftOf(w: QuotaWindow): number | null {
  if (w.remaining_percent === null) return null;
  return w.resets_at && Date.parse(w.resets_at) <= Date.now() ? 100 : Math.max(0, Math.min(100, w.remaining_percent));
}

/** The window that governs: the tightest one, where of several model groups the best counts (as the Broker does). */
export function tightestWindow(account: Account | undefined): QuotaWindow | null {
  const windows = (account?.windows ?? []).filter((w) => w.remaining_percent !== null);
  const low = (list: QuotaWindow[]) => list.reduce((a, b) => (leftOf(b)! < leftOf(a)! ? b : a));
  const alone = windows.filter((w) => !w.group);
  const groups = [...new Set(windows.flatMap((w) => (w.group ? [w.group] : [])))]
    .map((group) => low(windows.filter((w) => w.group === group)));
  const best = groups.length ? [groups.reduce((a, b) => (leftOf(b)! > leftOf(a)! ? b : a))] : [];
  const all = [...alone, ...best];
  return all.length ? low(all) : null;
}

/** Plans for the projects of its canvas: activated, and not made a plain executor since. */
export function plansNow(entity: Entity, brains: Brain[]): boolean {
  return entity.kind === "agent" && entity.role !== "worker" && brains.some((b) => b.brain_id === entity.brain_id && !b.revoked_at && !b.stood_down);
}

/** The other computer an agent is on; null for one on this computer. */
export const elsewhere = (nodeId: string | undefined, nodes: MachineNode[]): string | null => (nodes.some((n) => n.node_id === nodeId && !n.is_embedded) ? nodeId! : null);
/** Its name with that computer's, where the name does not say it already. */
export const nameAt = (name: string, node: string | null): string => (node && !name.includes(node) ? T(`${name}（${node}）`, `${name} (${node})`) : name);
/** Why the operator cannot make this agent a planner, in the server's words; "" when they can, or when it plans already. */
export const cannotPlan = (worker: Worker | undefined, plans: boolean): string => (plans ? "" : worker?.no_planner?.text ?? "");

/** Its own last turn said the quota is used up, and the reset is still to come. */
export const outOfQuota = (brain: Brain | undefined): boolean => Boolean(brain?.quota_resume_at && Date.parse(brain.quota_resume_at) > Date.now());

/** Inbox items that belong on this card: what the operator can settle right there. */
export function itemsFor(entity: Entity, inbox: InboxItem[], tasks: Task[]): InboxItem[] {
  if (entity.kind === "agent") {
    return inbox.filter((item) => {
      if (item.brain_id && item.brain_id === entity.brain_id) return true;
      const agent = item.agent_id ?? tasks.find((t) => t.task_id === item.task_id)?.target_agent;
      return agent !== undefined && agent === (entity.agent_id ?? entity.id);
    });
  }
  return inbox.filter((item) => ["awaiting_approval", "run_paused", "pr_failed"].includes(item.kind));
}

/** What an item about scheduled work carries besides. */
export const ruleOf = (item: InboxItem) => item as Pick<InboxItem, "kind"> & { rule_name?: string; reason?: { code?: string; failures?: number; summary?: string } };
/** Why scheduled work did not start, by the outcome the server names; null for one that only the server's own text explains. */
export function notStarted(outcome: string | undefined): string | null {
  switch (outcome) {
    case "no_brain": return T("这个项目现在没有能开工的规划者。", "This project has no orchestrator that can start it.");
    case "sync_blocked": return T("没能先把最新的代码拿进来。", "The newest code could not be brought in first.");
    case "skipped_open_run": return T("项目里还有一批没做完，这次没有开工。", "It did not start: another batch of this project is still open.");
    case "skipped_busy": return T("另一条定时正在开工，这次没有开工。", "It did not start: other scheduled work was starting.");
    case "skipped_sync_busy": return T("刚拿进来的代码还在检查，这次没有开工。", "It did not start: the code brought in last is still being checked.");
    default: return null;
  }
}

export function headline(item: InboxItem): string {
  const title = item.task_title ?? item.task_titles?.[0] ?? item.run_title ?? "";
  switch (item.kind) {
    case "review": if (item.no_changes) return T(`「${title}」等你看：没有改动任何文件`, `“${title}” needs a look: it changed no file`);
      return item.explore ? T(`「${title}」有结果了，等你看`, `“${title}” has a result for you`) : T(`「${title}」等你批准`, `“${title}” waits for your approval`);
    case "awaiting_approval": return T(`${item.task_count} 个任务等你同意开始`, item.task_count === 1 ? "1 task waits for your go-ahead" : `${item.task_count} tasks wait for your go-ahead`);
    case "agent_quota": return item.balance ? T("余额用完，等充值", "No balance left; waits for a top-up") : item.resets_at ? T(`额度用完，${clock(item.resets_at)} 重置`, `Out of quota until ${clock(item.resets_at)}`) : T("额度用完", "Out of quota");
    case "node_offline": return T("所在的电脑离线了", "Its computer is offline");
    case "failed_exhausted": return T(`「${title}」没做成`, `“${title}” failed`);
    case "merge_conflict": return T(`「${title}」合入时冲突`, `“${title}” conflicts with other work`);
    case "permission": return permissionHeadline(item, title);
    case "needs_decision": if (item.permission?.needs) return permissionHeadline(item, title);
      return T(`「${title}」需要你决定`, `“${title}” needs your decision`);
    case "run_paused": return T("这一批暂停了", "This batch is paused");
    case "executor_paused": return trouble(item.paused_reason) ? T(`${trouble(item.paused_reason)!.title}，已暂停`, `Paused: ${trouble(item.paused_reason)!.title.toLowerCase()}`)
      : isRefused(item) ? T("登录失效，已暂停", "Paused: its sign-in no longer works") : T("连续出错，已暂停", "Paused after repeated errors");
    case "task_stalled": return T(`「${title}」很久没有动静`, `“${title}” has gone quiet`);
    case "brain_message": return T("有话问你", "Has a question for you");
    case "tailnet_request": return requestText({ name: item.name ?? T("另一台电脑", "Another computer") });
    case "brain_stalled": if (item.reason === "sign_in") return T("规划者停下来了：登录没有被接受", "The orchestrator stopped: its sign-in was not accepted");
      return item.reason === "quota" || item.reason === "limit" ? T("规划者额度用完", "The orchestrator is out of quota") : T("规划者停下来了", "The orchestrator stopped");
    case "pr_failed": return T("没能开出 Pull Request", "The pull request could not be opened");
    case "memory_suggestion": return T("规划者建议把它记下的一件事用到所有项目", "The orchestrator suggests using something it noted in every project");
    case "timer_rule_disabled": return T(`定时开工「${ruleOf(item).rule_name}」已自动关掉`, `Scheduled work “${ruleOf(item).rule_name}” switched itself off`);
    case "timer_rule_blocked": return T(`定时开工「${ruleOf(item).rule_name}」这次没有开工`, `Scheduled work “${ruleOf(item).rule_name}” did not start this time`);
    default: return title || T("有一件事等你", "Something waits for you");
  }
}

/** Without its planner a project stands still, so this says more than that an agent is offline. */
export const plannerAway = (worker: Worker): string => T(`规划者所在的电脑离线（${worker.node_id}）`, `Offline: the orchestrator's computer (${worker.node_id})`);

/** What keeps an agent from working now, or that it is just being set up; null when it is ready. */
export function availability(entity: Entity, worker: Worker | undefined, nodes: MachineNode[], plans = false): Line | null {
  const id = entity.agent_id ?? entity.id;
  // Set up, on a machine that is online, but not reported by it yet: it is coming.
  if (!worker && nodes.some((n) => n.node_status === "ONLINE" && n.configured_executors.some((x) => x.agent_id === id))) return { tone: "run", text: T("正在启用", "Starting") };
  if (!worker || worker.node_status !== "ONLINE") return plans && worker ? { tone: "wait", text: plannerAway(worker) } : { tone: "off", text: T("离线", "Offline") };
  const now = troubleNow(worker);
  const works = worker.health === "READY" || worker.health === "HEALTHY";
  if ((now ? now.signIn : works) && signInNeed(worker, nodes)) return { tone: "wait", text: signedOutText() }; // one refused later is an item of its own
  return now || !works ? { tone: "wait", text: now?.title ?? T("暂时用不了", "Not usable right now") } : null;
}

/** Its last turn as the planner did not finish: it tries again by itself, or has stopped. */
export function turnTrouble(brain: Brain | undefined): Line | null {
  if (!brain?.managed || brain.turn) return null;
  if (brain.driver_state === "CIRCUIT_OPEN") return { tone: "wait", text: T("规划者停下来了", "The orchestrator stopped") };
  return brain.driver_state === "FAILED" && !outOfQuota(brain) ? { tone: "wait", text: T("这一轮没做完，稍后再试", "Its last turn failed; it tries again soon") } : null;
}

/** Its quota or its money is used up: until when, as its own last turn or its account says. */
export function noQuota(worker: Worker | undefined, brain: Brain | undefined): Line | null {
  if (outOfMoney(worker?.account)) return { tone: "wait", text: T("余额用完，等充值", "No balance left; waits for a top-up") };
  const window = tightestWindow(worker?.account);
  const until = outOfQuota(brain) ? brain!.quota_resume_at : window && leftOf(window) === 0 ? window.resets_at : undefined;
  if (until === undefined) return null;
  return { tone: "wait", text: until ? T(`额度用完，${clock(until)} 重置`, `Out of quota until ${clock(until)}`) : T("额度用完", "Out of quota") };
}

export interface CardView { lines: Line[]; items: InboxItem[]; progress: number | null }

export function agentCard(
  entity: Entity, worker: Worker | undefined, brain: Brain | undefined, runs: Run[], inbox: InboxItem[], nodes: MachineNode[] = [], projectId = "",
): CardView {
  const id = entity.agent_id ?? entity.id;
  const tasks = openRuns(runs).flatMap((run) => run.tasks).filter((task) => task.target_agent === id);
  const items = itemsFor(entity, inbox, runs.flatMap((run) => run.tasks));
  const lines: Line[] = [];
  const trouble = availability(entity, worker, nodes, Boolean(brain));
  if (trouble) lines.push(trouble);
  const does = planning(brain, projectId);
  if (does) lines.push({ tone: "run", text: PLANNING_SAYS[does]() });
  for (const task of tasks.filter((t) => RUNNING.includes(t.status))) lines.push({ tone: "run", text: task.title });
  const settled = new Set(items.map((item) => item.task_id));
  for (const task of tasks.filter((t) => t.status === "IN_REVIEW" && !settled.has(t.task_id))) {
    lines.push({ tone: "run", text: T(`${task.title}，等规划者审查`, `${task.title}: waits for the orchestrator's review`) });
  }
  // One line for one quota limit, with the next step beside it.
  const queued = tasks.filter((t) => t.status === "QUEUED" && !settled.has(t.task_id));
  if (queued.length) {
    const reset = queued.find((t) => t.waiting?.resets_at)?.waiting?.resets_at;
    lines.push(reset && !items.some((i) => i.kind === "agent_quota")
      ? { tone: "wait", text: T(`额度用完，${clock(reset)} 继续`, `Out of quota, goes on at ${clock(reset)}`) }
      : { tone: "idle", text: T(`${queued.length} 个任务排队`, `${queued.length} queued`) });
  }
  const out = turnTrouble(brain) ?? noQuota(worker, brain);
  if (!lines.length && !items.length && out) lines.push(out);
  if (!lines.length && !items.length) {
    const done = tasks.filter((t) => t.status === "ACCEPTED").length;
    lines.push(done
      ? { tone: "ok", text: T(`${done} 个任务已合入`, `${done} ${done === 1 ? "task" : "tasks"} merged`) }
      : { tone: "ok", text: T("空闲", "Ready") });
  }
  return {
    lines, items, progress: null };
}

export function projectCard(project: Project | undefined, runs: Run[], entity: Entity, inbox: InboxItem[], asks = false): CardView {
  const items = itemsFor(entity, inbox, []);
  const open = openRuns(runs);
  const tasks = open.flatMap((run) => run.tasks).filter((t) => !["CANCELLED", "DROPPED"].includes(t.status));
  if (!project?.integration_commit) {
    return { lines: [{ tone: "wait", text: T("还没有代码", "No code yet") }], items, progress: null };
  }
  if (open.length && tasks.length) {
    const done = tasks.filter((t) => t.status === "ACCEPTED").length;
    return {
      lines: [{ tone: tasks.some((t) => RUNNING.includes(t.status)) ? "run" : "idle", text: T(`${done} / ${tasks.length} 已完成`, `${done} of ${tasks.length} done`) }],
      items, progress: done / tasks.length,
    };
  }
  if (open.length) return { lines: [asks ? { tone: "wait", text: T("规划者在等你回话", "The orchestrator waits for your answer") } : { tone: "idle", text: T("等规划者拆任务", "Waits to be planned") }], items, progress: null };
  return { lines: [{ tone: "ok", text: T("可以说目标了", "Ready for a goal") }], items, progress: null };
}

/** Agents that could take over a task from `from`: on this canvas, online, not at work, with quota as far as known;
 *  those with nothing queued come first. */
export function takeovers(from: string, entities: Entity[], workers: Worker[], runs: Run[]): Entity[] {
  const busy = new Set(openRuns(runs).flatMap((r) => r.tasks).filter((t) => RUNNING.includes(t.status)).map((t) => t.target_agent));
  const queued = (entity: Entity) => openRuns(runs).flatMap((r) => r.tasks)
    .filter((t) => t.status === "QUEUED" && t.target_agent === (entity.agent_id ?? entity.id)).length;
  return entities.filter((entity) => {
    const id = entity.agent_id ?? entity.id;
    const worker = workers.find((w) => w.agent_id === id && w.node_status === "ONLINE");
    if (entity.kind !== "agent" || id === from || !worker || busy.has(id) || outOfMoney(worker.account)) return false;
    const window = tightestWindow(worker.account);
    return window === null || leftOf(window)! > 0;
  }).sort((a, b) => queued(a) - queued(b));
}

/** DeepSeek Harness names a model as `["provider","model"]`: show it as people write it. */
export function modelName(id: string): string {
  if (!id.startsWith("[\"")) return id;
  try {
    const [provider, model] = JSON.parse(id) as string[];
    return `${model} (${provider})`;
  } catch { return id; }
}

/** Whoever uses it now stands in the place of "Reachable", never in that of a problem. */
export function envCard(env: Entity, locks?: Snapshot["env_locks"], name: (agent: string | undefined) => string = (id) => id ?? ""): CardView {
  const [state, use] = [envState(env.status), inUse(env.id, locks, name)];
  return { lines: [...(use && state.tone !== "wait" ? [] : [state]), ...(use ? [use] : [])], items: [], progress: null };
}

/** Every token an agent used for its tasks, over all their attempts, and as the planner of a batch, as its command-line
 * tool reports them. */
export function tokensUsed(runs: Run[], agentId: string, brainId?: string): number {
  return [...runs.flatMap((r) => r.tasks).filter((t) => t.target_agent === agentId).map((t) => t.usage), ...runs.filter((r) => brainId && r.owner_brain_id === brainId).map((r) => r.brain_usage)]
    .reduce((n, u) => n + (u?.input_tokens ?? 0) + (u?.cache_read_tokens ?? 0) + (u?.cache_write_tokens ?? 0) + (u?.output_tokens ?? 0), 0);
}
export const shortCount = (n: number): string => (n < 1000 ? String(n) : n < 999_500 ? `${(n / 1000).toFixed(n < 9950 ? 1 : 0)}k` : `${(n / 1e6).toFixed(1)}M`);

const BROKER_TOOLS: [RegExp, () => string][] = [
  [/^(submit_task_dag|dispatch_single_task)$/, () => T("派出任务", "Handing out tasks")], [/^create_or_update_run$/, () => T("开始新的一批任务", "Setting up a batch")],
  [/^accept_and_merge_task$/, () => T("批准一个结果", "Accepting a result")], [/^(reject_and_requeue_task|retry_task)$/, () => T("让一个任务再做一次", "Sending a task back")],
  [/^get_task_report$/, () => T("看交回来的结果", "Reading a result")], [/^reply_to_operator$/, () => T("给你写回复", "Writing to you")],
  [/^(finish_run|write_milestone_report)$/, () => T("给这一批收尾", "Closing the batch")], [/^(remember_note|forget_note)$/, () => T("整理记忆", "Updating its notes")],
  [/^(cancel_task|trip_circuit_breaker)$/, () => T("停下任务", "Stopping work")], [/./, () => T("看项目的进展", "Looking at the project")],
];
const short = (path: string): string => (/^(\/|[A-Za-z]:\\)/.test(path) ? path.split(/[\\/]/).slice(-2).join("/") : path);
/** What an agent's command-line tool reported last, in plain words where it is one of the tools every one of them has. */
export function activity(said: string): string {
  const failed = said.startsWith("❌");
  const step = said.replace(/^(🔧|💬|❌)\s*/u, "").trim();
  // DeepSeek Harness writes its tools in lower case; a word before a quoted file is one, a command stands in quotes itself.
  const plain = step.replace(/^(read|write|edit|glob|grep|apply_patch)(?= `|$)/, (tool) => (tool === "apply_patch" ? "Edit" : tool[0]!.toUpperCase() + tool.slice(1))).replaceAll("`", "");
  const broker = /^MCP ma-broker\.(\w+)/.exec(plain)?.[1];
  const [, name, rest = ""] = /^(Read|Write|Edit|MultiEdit|NotebookEdit|Grep|Glob|Bash)(?: (.+))?$/.exec(plain) ?? [];
  const what = rest === "finished" || rest === "failed" ? "" : short(rest);
  const text = broker ? BROKER_TOOLS.find(([tool]) => tool.test(broker))![1]()
    : !name ? plain
      : name === "Read" ? (what ? T(`读 ${what}`, `Reading ${what}`) : T("读文件", "Reading files"))
        : name === "Bash" ? T("运行命令", "Running a command")
          : /^G/.test(name) ? (what ? T(`搜索 ${what}`, `Searching for ${what}`) : T("搜索代码", "Searching the code"))
            : what ? T(`修改 ${what}`, `Editing ${what}`) : T("修改文件", "Editing files");
  return failed ? T(`没成功：${text}`, `Did not work: ${text}`) : text;
}
