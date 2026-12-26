import { useState } from "react";
import { api, q } from "./api";
import { onTheComputer } from "./phoneText";
import { T, clock } from "./i18n";
import { headline, notStarted, ruleOf, takeovers } from "./model";
import { topUp } from "./balance";
import { isRefused, refusedText } from "./signIn";
import { requestMeans } from "./tailnetText";
import { givesMore, needsText, permissionLabel, sandboxHint, waitingText } from "./permissionText";
import type { Entity, InboxItem, Worker } from "./types";
import { useAct, useSay } from "./ui";
import { entityOf, type Workspace } from "./workspace";
import { trouble } from "./workbuddy";
import { DROP, sure } from "./controls";

export interface Desk {
  ws: Workspace; projectId: string; entities: Entity[]; refresh: () => Promise<void>;
  openTask: (taskId: string) => void; seeChanges: (taskId: string) => void; /** The tasks whose changes are on screen, and BATCH for a whole batch. */ reviewing: ReadonlySet<string>; /** The operator has decided about a task. */ settled: (taskId: string) => void; browse: () => void; openChat: (conversationId?: string) => void; openMemory: () => void; openMachines: () => void; openTailscale: () => void; /** Merged work waits to be delivered. */ unsent: boolean;
}

const LABELS: Record<string, [string, string]> = {
  accept: ["批准", "Approve"], view_diff: ["看改动", "See changes"], approve: ["同意开始", "Go ahead"], retry: ["重试", "Retry"],
  drop: ["放弃这个任务", "Drop it"], resume: ["继续", "Resume"], reply: ["回复", "Reply"], dismiss: ["知道了", "Got it"],
  open_task: ["看详情", "Details"], open_run: ["看任务", "See tasks"], open_nodes: ["看电脑", "See computers"], redo: ["打回重做", "Send back"],
  refresh_account: ["重新读额度", "Check quota again"], retry_pr: ["再试一次", "Try again"], wake_brain: ["叫醒规划者", "Wake the orchestrator"],
  promote_note: ["用到所有项目", "Use in every project"], keep_note: ["只用在这个项目", "Only this project"],
  enable_rule: ["重新启用", "Switch on again"], run_rule_now: ["再试一次", "Try again"], dismiss_fire: ["知道了", "Got it"],
};

/** The changes are on screen with their own buttons: no second pair of them beside it. */
export const Reviewing = () => <p className="h">{T("正在看改动", "Its changes are open")}</p>;

/** The buttons that settle one inbox item, on a card, in the chat and in the panel. `primary` makes the first one orange. */
export function ItemActions({ item, desk, primary, most }: { item: InboxItem; desk: Desk; primary?: boolean; most?: number }) {
  const { busy, act } = useAct();
  const say = useSay();
  const [asking, setAsking] = useState(false);
  const { ws, projectId } = desk;
  const buttons: { label: string; run: () => void; /** Decides nothing: a small card never leaves it out beside a button that does. */ look?: boolean; /** Never the orange one, also where a phone has no other. */ drops?: boolean }[] = [];

  const send = (path: string, method: string, body?: unknown, done?: string) => act(async () => {
    const result = await api<{ merged?: boolean; status?: string; reasons?: string[]; fire?: { outcome: string; reason: string | null } }>(path, method, body);
    // Accepting may be held back (a review is missing, files outside the scope): say so instead of "done".
    // Scheduled work that is tried again may not start this time either.
    const fire = result?.fire;
    say(fire ? fire.outcome === "started" ? T("已开工", "Started") : notStarted(fire.outcome) ?? fire.reason ?? T("这次没有开工", "It did not start")
      : result?.merged === false && result.reasons?.length ? result.reasons.join(" ") : done ?? T("已处理", "Done"));
    await desk.refresh();
    if (result?.merged !== false && item.task_id) desk.settled(item.task_id);
  });

  if (item.kind === "agent_quota" && item.agent_id) {
    const other = takeovers(item.agent_id, desk.entities, ws.snap.workers, ws.snap.snapshot?.runs ?? [])[0];
    const tasks = item.task_ids ?? [];
    if (other) {
      buttons.push({
        label: T(`改派给 ${other.name}`, `Give to ${other.name}`),
        run: () => void act(async () => {
          for (const taskId of tasks) {
            await api(`/api/live/tasks/${q(taskId)}/retry`, "POST", { project_id: projectId, next_target_agent: other.agent_id ?? other.id });
          }
          say(T(`已交给 ${other.name}`, `${other.name} takes it from here`));
          await desk.refresh();
        }),
      });
    }
  }
  // Approved or refused where the numbers are compared, and nowhere else.
  if (item.kind === "tailnet_request") buttons.push({ label: T("核对并回答", "Check and answer"), run: desk.openTailscale });
  const actions = (item.kind === "tailnet_request" ? [] : [...item.actions]).sort((a, b) => Number(b.id === "accept") - Number(a.id === "accept"));
  for (const action of actions) {
    const label = LABELS[action.id];
    const text = permissionLabel(action, item) ?? (action.id === "wake_brain" && isRefused(item) ? T(...LABELS.resume!) : item.balance && action.id === "refresh_account" ? T("重新读余额", "Check balance again") : label ? T(...label) : action.id);
    if (action.id === "view_diff") {
      const id = item.task_id;
      if (id) buttons.push({ label: text, look: true, run: () => desk.seeChanges(id) });
    } else if (action.id === "open_task") {
      const id = item.task_id;
      if (id) buttons.push({ label: text, look: true, run: () => desk.openTask(id) });
    } else if (action.id === "open_run") {
      const id = item.task_ids?.[0];
      if (id) buttons.push({ label: text, look: true, run: () => desk.openTask(id) });
    } else if (action.id === "open_nodes") buttons.push({ label: text, run: desk.openMachines });
    else if (action.id === "reply") buttons.push({ label: text, run: () => desk.openChat(item.conversation_id) });
    else if (action.input) buttons.push({ label: text, run: () => setAsking(true) });
    else if (action.method !== "GET") {
      buttons.push({ label: text, drops: action.id === "drop", run: async () => {
        if (action.id === "drop" && !(await sure(DROP()))) return;
        // A card has room for the headline only.
        if (most && (givesMore(action) || action.id === "promote_note") && !(await sure({ title: headline(item), text: itemDetail(item, desk), act: text }))) return;
        void send(action.path, action.method, action.body ?? {});
      } });
    }
  }
  const input = item.actions.find((a) => a.input && a.id !== "reply");
  if (asking && input) {
    return (
      <form className="inline" onKeyDown={(e) => { if (e.key === "Escape") setAsking(false); }} onSubmit={(e) => {
        e.preventDefault();
        const text = String(new FormData(e.currentTarget).get("text") ?? "").trim();
        if (text) void send(input.path, input.method, { ...input.body, [input.input!]: text }, T("已打回", "Sent back")).then(() => setAsking(false));
      }}>
        <textarea name="text" autoFocus aria-label={T("要改什么", "What to change")} placeholder={T("要改什么？", "What should change?")} />
        <div className="acts"><button disabled={busy}>{T("打回重做", "Send back")}</button>
          <button type="button" className="ghost" onClick={() => setAsking(false)}>{T("取消", "Cancel")}</button></div>
      </form>
    );
  }
  return (<>
    {item.on_the_computer && !most && <p className="h">{buttons.some((b) => !b.look) ? T("其余的选择在电脑上。", "The other choices are on the computer.") : onTheComputer()}</p>}
    <div className="acts">
      {buttons.slice(0, most).map((b, i) => <button key={b.label} disabled={busy} data-look={b.look} className={primary && i === 0 && !b.drops ? "you" : ""} title={b.label} onClick={b.run}>{b.label}</button>)}
    </div></>
  );
}

/** One or two sentences of background to an item, for the places with room for them. */
export function itemDetail(item: InboxItem, desk: Desk): string {
  const who = item.agent_id ? desk.entities.find((e) => (e.agent_id ?? e.id) === item.agent_id)?.name ?? item.agent_id : "";
  const reason = typeof item.reason === "object" ? item.reason : undefined;
  if (item.kind === "permission") {
    const wait = item.permission?.waiting;
    const worker = desk.ws.snap.workers.find((w) => w.agent_id === item.agent_id);
    return wait ? [waitingText(wait, who), wait.level !== "full" && sandboxHint(worker?.executor_type, desk.ws.nodes.find((n) => n.node_id === worker?.node_id)?.host_os, wait.gaps ?? [])].filter(Boolean).join(T("", " ")) : reason?.summary ?? "";
  }
  if (item.kind === "needs_decision" && item.permission?.needs) return needsText(item.permission.needs, who, desk.ws.snap.workers.find((w) => w.agent_id === item.agent_id)?.ceiling, item.needs_permission?.gaps);
  switch (item.kind) {
    case "review": {
      const outside = item.scope_outside;
      const base = item.own_work
        ? T(`这是 ${who} 自己做的，验收已通过，但它不能批准自己的改动。`, `${who} did this itself. The checks passed, but it may not approve its own work.`)
        : T(`${who} 做完了，验收命令已通过。`, `${who} finished it and the checks passed.`);
      if (item.no_changes) return T("注意：它没有改动任何文件。", "Careful: it changed no file. ") + base;
      return outside
        ? base + T(`改了范围以外的 ${outside.count} 个文件：${outside.files.slice(0, 3).join("、")}。`, ` ${outside.count} changed files are outside its scope: ${outside.files.slice(0, 3).join(", ")}.`)
        : base;
    }
    case "awaiting_approval": return (item.task_titles ?? []).join(T("、", ", "));
    case "agent_quota": if (item.balance) return T(`${item.task_count ?? 1} 个任务在等。`, `${item.task_count ?? 1} waiting. `) + topUp() + T("也可以换人接着做。", " Or someone else can continue.");
      return T(
      `${item.task_count ?? 1} 个任务在等。${item.resets_at ? `${clock(item.resets_at)} 会自动继续，` : ""}也可以换人接着做。`,
      `${item.task_count ?? 1} waiting. ${item.resets_at ? `It goes on by itself at ${clock(item.resets_at)}, or` : "Or"} someone else can continue.`,
    );
    case "merge_conflict": return (reason?.conflict_files ?? []).join(T("、", ", "));
    case "brain_message": return item.text ?? "";
    case "tailnet_request": return T(`两台电脑上都该是 ${item.code ?? ""}。`, `Both computers should show ${item.code ?? ""}. `) + requestMeans();
    case "memory_suggestion": return T(`「${item.text ?? ""}」`, `“${item.text ?? ""}”`);
    case "timer_rule_disabled": { const n = ruleOf(item).reason?.failures; return n ? T(`它开的工作连续失败了 ${n} 次。`, `The work it started failed ${n} times in a row.`) : ""; }
    case "timer_rule_blocked": { const why = ruleOf(item).reason, known = notStarted(why?.code); return [known, why?.code !== "no_brain" && why?.summary].filter(Boolean).join(T("", " ")); }
    case "brain_stalled": {
      if (item.resume_at) return T(`${clock(item.resume_at)} 自动继续。`, `It goes on by itself at ${clock(item.resume_at)}.`);
      const said = item.paused_reason ? T(`它最后说：「${item.paused_reason}」`, `It last said: “${item.paused_reason}”`) : "";
      return [isRefused(item) && T("重新登录，再点「继续」，它会接着做没做完的。", "Sign in again, then press Resume: it goes on with what is left."), trouble(item.paused_reason)?.text ?? said].filter(Boolean).join(T("", " "));
    }
    case "run_paused": {
      const failed = failuresInARow(item.paused_reason);
      if (failed) return T(`连续失败了 ${failed} 次，所以先停下。看看失败的任务，处理好再点「继续」。`, `${failed} failures in a row, so it stopped. Look at the failed tasks, then press Resume.`);
      const hours = /duration limit \(([\d.]+) h/.exec(item.paused_reason ?? "")?.[1];
      return hours ? T(`这一批超过了 ${hours} 小时的时间上限。正在做的会做完，不再开始新的；点「继续」再给它同样长的时间。`,
        `This batch went over its limit of ${hours} hours. Tasks under way finish and no new ones start; Resume gives it as long again.`) : item.paused_reason ?? "";
    }
    default: { const said = reason?.blockers?.join(" ") || reason?.summary || item.paused_reason || ""; return trouble(said)?.text ?? refusedText(item) ?? said; }
  }
}

/** The Broker stops a batch after so many failures in a row, and says it in these words. */
const failuresInARow = (said: string | null | undefined): string | undefined => /Consecutive failures reached threshold \((\d+)/.exec(said ?? "")?.[1];
/** Why a batch was paused, as the conversation tells it afterwards. */
export function pausedText(said: string | undefined): string {
  const failed = failuresInARow(said);
  return failed ? T(`连续失败了 ${failed} 次`, `${failed} failures in a row`) : (said ?? "").replace(/^Circuit breaker OPEN for '[^']*': /, "");
}

/** What draws the mark of an agent, by its id or by that of the orchestrator it is. */
export function markOf(desk: Desk, id: string | null | undefined): { entity?: Entity; worker?: Worker } {
  const entity = id ? desk.entities.find((e) => (e.agent_id ?? e.id) === id || e.brain_id === id) : undefined;
  return { entity, worker: desk.ws.snap.workers.find((w) => w.agent_id === (entity ? entity.agent_id ?? entity.id : id)) };
}
export const agentName = (desk: Desk, id: string | null | undefined): string =>
  (id && (desk.entities.find((e) => (e.agent_id ?? e.id) === id)?.name ?? entityOf(desk.ws.state, id)?.name)) || id || "";
