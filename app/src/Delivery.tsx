import { useCallback, useEffect, useRef, useState } from "react";
import { api, q } from "./api";
import { Connections, TokenForm } from "./Connect";
import { PHONE } from "./frame";
import { T, lang } from "./i18n";
import { useJointDelivery } from "./JointDelivery";
import { deliverySettings, usePlaces } from "./Sources";
import { fromLines } from "./Project";
import type { DeliverTab, Handover } from "./Review";
import { REFUSED } from "./Start";
import type { Delivery, Project } from "./types";
import { Dialog, useAct, useSay } from "./ui";

/** `own_branch`: the branch of its own a result can go to where it cannot be merged or proposed. At a Git address it has a
    `base`, which stays as it is. `ahead`: whether there is anything to deliver to such an address, as far as is known here. */
type Plan = Omit<Delivery, "details" | "last"> & {
  ahead?: number | null; last?: { at: string; kind: "land" | "export" | "write_back" | "push"; branch: string | null } | null;
  details: Omit<Delivery["details"], "own_branch"> & { host?: string; blocked?: string; own_branch?: { branch: string; up_to_date: boolean; base?: string; address?: string } };
};
interface PushJob { status: string; result?: { outcome: string; code?: string; message?: string } | null }
interface Sync { ahead: number | null; reason_code: string | null }
interface LandJob { status: string; step?: string; result?: { outcome: string; message?: string } | null }
interface PullRequest { status: string; pr_number: number | null; pr_url: string | null; error?: string }
const pause = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** What the click does, with the real names. */
export function sentence(plan: Plan): string {
  const d = plan.details;
  switch (plan.kind) {
    case "land": return T(`跑一遍完整检查，通过后合入 ${d.path} 的 ${d.branch} 分支。`, `Runs the full check, then merges into ${d.branch} at ${d.path}.`);
    case "pull_request": return T(`把结果推到 ${d.repository} 的 ${d.head} 分支，并开一个合到 ${d.base} 的 Pull Request。`, `Pushes the result to ${d.head} of ${d.repository} and opens a pull request into ${d.base}.`);
    case "write_back": return T(`把改过的文件写回 ${d.path}，覆盖那里的旧文件。`, `Writes the changed files back to ${d.path}, over the old ones.`);
    case "node_export": return T(`把结果送回 ${d.node_id} 上的 ${d.path}。`, `Takes the result back to ${d.path} on ${d.node_id}.`);
    default: return plan.reason ?? "";
  }
}

/** Said where a result leaves without anything having tested it as a whole: a delivery into a branch asks for a check command itself.
    `late`: one was entered only now, which tests nothing that is there already. */
export function bareText({ kind, details: d }: Pick<Plan, "kind" | "details">, late = false): string {
  const none = late ? T("验收命令从下一个任务开始用，这次合起来的结果没有检查过", "The check command counts from the next task on; nothing has tested this result as a whole")
    : T("这个项目没有验收命令，合起来的结果没有检查过", "This project has no check command, so nothing has tested the result as a whole");
  return kind === "write_back" ? none + T("，会直接写回你的文件夹。", ". It is written straight into your folder.")
    : kind === "node_export" ? none + T(`，会直接写回 ${d.node_id} 上的文件夹。`, `. It is written straight into the folder on ${d.node_id}.`) : none + T("。", ".");
}

/** Why it cannot be delivered now. What has no words here comes as the server put it. */
function whyNot({ reason_code, reason, details: d }: Plan): string {
  switch (reason_code) {
    case "no_code": return T("项目里还没有代码。", "the project has no code yet.");
    case "no_run": return T("还没有一批任务做完并合入。", "no batch has been finished and merged yet.");
    case "run_not_finished": return T("这一批还没有结束。", "this batch has not ended yet.");
    case "nothing_merged": return T("这一批没有合入任何改动。", "this batch merged nothing.");
    case "pr_off": return T("这个项目关掉了 Pull Request，在项目卡片的设置里可以打开。", "pull requests are switched off for this project; its card's settings switch them on.");
    case "pr_address": return T("项目的 Git 地址不是一个仓库的地址。", "the project's Git address is not that of a repository.");
    case "busy": return T("上一次交付还在进行。", "the last delivery is still under way.");
    case "missing_dir": return T(`${d.path} 已经不在了。`, `${d.path} is no longer there.`);
    case "kind_changed": return T(`${d.path} 现在是 Git 仓库了，打开时还是普通文件夹，所以不会写回。`, `${d.path} is a Git repository now. It was a plain folder when it was opened, so nothing is written back.`);
    case "in_the_way": return T(`${d.path} 里有别的文件挡在要写回的位置上：${d.blocked}。移走后再交付。`, `other files in ${d.path} are where the project's would go: ${d.blocked}. Move them away first.`);
    default: return reason ?? "";
  }
}
/** What a push to a Git address ended with, in the operator's words. */
const REJECTED: [string, string] = ["那个分支上有别人的新提交，没有覆盖。先处理那个分支，再交付。", "That branch has new commits of someone else's, and they were not overwritten. Settle that branch first, then deliver again."];
/** Another refusal of the host than that: a rule of its own, in its words. */
const byRule = (said = "") => said.includes("[remote rejected]");
const signIn = (code?: string) => ["auth_required", "auth_failed", "login_no_access", "login_reconnect"].includes(code ?? "");

const STEP: Record<string, [string, string]> = {
  verify: ["正在跑完整检查…", "Running the full check…"], fast_forward: ["检查通过，正在合入…", "Checks passed, merging…"], push: ["检查通过，正在推送…", "Checks passed, pushing…"],
};
/** Where the result went last, as the Broker recorded it. */
function deliveredText({ last, details }: Plan): string | null {
  if (!last) return null;
  const path = details.path ?? "";
  if (last.kind === "push") return T(`已推到 ${details.own_branch?.address ?? ""} 的分支 ${last.branch}`, `Pushed to the branch ${last.branch} of ${details.own_branch?.address ?? "its address"}`);
  return last.kind === "land" ? T(`已交付：合入 ${path} 的 ${last.branch}`, `Delivered: merged into ${last.branch} of ${path}`)
    : last.kind === "export" ? T(`已放到 ${path} 的分支 ${last.branch}`, `Put on the branch ${last.branch} of ${path}`) : T(`已交付：写回 ${path}`, `Delivered: written back to ${path}`);
}

/** Whether finished work waits to be delivered, and the one button that delivers it. */
export function useDelivery(projectId: string | null, commit: string | null, idle: boolean, refresh: () => Promise<void>, tab: DeliverTab, project?: Project) {
  const places = usePlaces(projectId);
  const joint = useJointDelivery(projectId, places ?? [], commit, idle, refresh, tab);
  const one = useOneDelivery(places?.length === 0 ? projectId : null, commit, idle, refresh, tab, project);
  return places?.length ? joint : one;
}

/** What decides whether a result can go into the main branch: changed, the delivery is asked about again. */
const checksOf = (project?: Project) => JSON.stringify([project?.config.default_verification_commands ?? [], project?.config.land_verification_commands ?? []]);

function useOneDelivery(projectId: string | null, commit: string | null, idle: boolean, refresh: () => Promise<void>, tab: DeliverTab, project?: Project) {
  const checks = checksOf(project);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [ahead, setAhead] = useState(0);
  const { open } = tab;
  const [filling, setFilling] = useState(false); // a check command is entered, on the operator's own wish
  const [late, setLate] = useState<string | null>(null); // the result that was there when it was
  const [choosing, setChoosing] = useState(false); // where it goes while no check command could test it; or who signs in there
  const [denied, setDenied] = useState("");
  const [step, setStep] = useState("");
  const { busy, act } = useAct();
  const say = useSay();
  // What was read about the project left a moment ago is not this one's, and neither is its open delivery.
  const here = useRef(projectId);
  here.current = projectId;
  useEffect(() => { setChoosing(false); setFilling(false); setLate(null); setDenied(""); setPlan(null); setAhead(0); setStep(""); setCommand(""); }, [projectId]);
  const load = useCallback(async () => {
    if (!projectId || !commit || !idle) { setAhead(0); return; }
    const url = `/api/live/projects/${q(projectId)}`;
    const [sync, next] = await Promise.all([api<Sync>(`${url}/sync`), api<Plan>(`${url}/delivery`)]);
    if (here.current !== projectId) return;
    if ((next.kind as string) === "several") { setAhead(0); return; } // its places could not be read yet
    const done = (next.kind === "pull_request" && next.details.pull_request?.up_to_date) || (!next.available && next.details.own_branch?.up_to_date);
    setPlan(next);
    // A pull request has its own record of what it holds; elsewhere the commits the destination lacks decide.
    setAhead(done ? 0 : next.kind === "pull_request" && next.available ? 1 : sync.ahead ?? next.ahead ?? 0);
  }, [projectId, commit, idle, lang, checks]);
  useEffect(() => {
    const read = () => void load().catch(() => setAhead(0));
    read();
    deliverySettings.addEventListener("change", read);
    return () => deliverySettings.removeEventListener("change", read);
  }, [load]);

  const undoing = plan?.reason_code === "undo_open"; // ends by itself, also without a new commit
  useEffect(() => {
    if (!undoing) return;
    const timer = setInterval(() => void load().catch(() => undefined), 2000);
    return () => clearInterval(timer);
  }, [undoing, load]);

  const deliver = () => void act(async () => {
    const url = `/api/live/projects/${q(projectId!)}`;
    let done = T("已交付", "Delivered");
    if (plan!.kind === "land") {
      let job = await api<LandJob>(`${url}/integration/land-main`, "POST", {});
      while (job.status === "running") {
        setStep(job.step ?? "");
        await pause(1000);
        job = (await api<{ job: LandJob }>(`${url}/integration/land-main`)).job;
      }
      if (job.result?.outcome !== "landed") throw new Error(job.result?.message || T("没有合入", "Nothing was merged"));
      done = T(`已合入 ${plan!.details.branch}`, `Merged into ${plan!.details.branch}`);
    } else if (plan!.kind === "pull_request") {
      const path = `/api/live/runs/${q(plan!.run_id!)}/pull-request`;
      let pr = await api<PullRequest>(path, "POST");
      while (["PENDING", "PUBLISHING"].includes(pr.status)) { await pause(1500); pr = await api<PullRequest>(path); }
      if (pr.status !== "OPENED") throw new Error(pr.error || T("没能开出 Pull Request", "The pull request could not be opened"));
      done = T(`已开出 Pull Request #${pr.pr_number}`, `Pull request #${pr.pr_number} is open`);
    } else if (plan!.kind === "write_back") {
      await api(`${url}/integration/export`, "POST");
    } else {
      const started = await api<{ diag_id: string }>(`${url}/integration/export-to-node`, "POST");
      for (;;) {
        const diag = await api<{ status: string; result?: { summary?: string } }>(`/api/live/diagnostics/${q(started.diag_id)}`);
        if (diag.status === "FAILED") throw new Error(diag.result?.summary || T("没有送达", "Not delivered"));
        if (diag.status === "PASSED") break;
        await pause(1500);
      }
    }
    tab.close();
    say(done);
    await Promise.all([refresh(), load()]);
  }).finally(() => setStep(""));

  /** Without a check command nothing goes into the main branch; a branch of its own is always open to it. */
  const aside = () => void act(async () => {
    const made = await api<{ branch: string }>(`/api/live/projects/${q(projectId!)}/integration/export`, "POST");
    tab.close(); setChoosing(false);
    say(T(`已放到新分支 ${made.branch}，${plan!.details.branch} 没有动`, `It is on the new branch ${made.branch}; ${plan!.details.branch} is unchanged`));
    await Promise.all([refresh(), load()]);
  });
  const [command, setCommand] = useState("");
  const saveChecks = () => void act(async () => {
    await api(`/api/live/projects/${q(projectId!)}/default-verification`, "PUT", { commands: fromLines(command, []) });
    if (filling) { setFilling(false); setLate(commit); say(T("已保存，从下一个任务开始用它检查", "Saved; tasks are checked with it from the next one")); }
    await Promise.all([refresh(), load()]);
  });
  const form = PHONE ? <p className="h">{T("验收命令要在电脑上填。", "A check command is entered on the computer.")}</p> : <form onSubmit={(e) => { e.preventDefault(); saveChecks(); }}>
    <label className="lbl">{T("验收命令", "Check command")}<input type="text" className="mono" autoFocus spellCheck={false} placeholder="npm test" value={command} onChange={(e) => setCommand(e.target.value)} /></label>
    <p className="h">{T("平时怎么测试这个项目，就填什么。以后每个任务也用它检查。", "Whatever you test this project with. Every task is checked with it from now on.")}</p>
    <div className="acts"><button className="pri" disabled={busy || !command.trim()}>{T("保存", "Save")}</button></div></form>;

  /** No pull requests at this address: the result goes to a branch of its own there. */
  const push = () => void act(async () => {
    const url = `/api/live/projects/${q(projectId!)}/upstream`;
    let { job } = await api<{ job: PushJob }>(`${url}/push`, "POST", {});
    while (job.status === "running") { await pause(1000); job = (await api<{ job: PushJob }>(`${url}/job`)).job; }
    const { outcome = "", code = "", message } = job.result ?? {};
    if (signIn(code)) { setDenied(code); setChoosing(true); return; }
    if (!["pushed", "up_to_date"].includes(outcome)) throw new Error(byRule(message) ? T(`对方没有接受这次推送：${message}`, `The host did not take the push: ${message}`) : outcome === "rejected" ? T(...REJECTED) : REFUSED[code] ? T(...REFUSED[code]) : message || T("没有推上去", "It was not pushed"));
    tab.close(); setChoosing(false); setDenied("");
    say(T(`已推到新分支 ${own!.branch}，${own!.base} 没有动`, `It is on the new branch ${own!.branch}; ${own!.base} is unchanged`));
    await Promise.all([refresh(), load()]);
  });

  const waiting = ahead > 0 && plan !== null && plan.kind !== null;
  const own = plan?.kind === "pull_request" && plan.details.own_branch ? plan.details.own_branch : null;
  const apart = plan?.kind === "pull_request" && plan.reason_code === "no_credential"; // nobody is signed in to open the pull request
  const unchecked = plan?.reason_code === "no_verification" && plan.details.own_branch ? plan.details.own_branch : null;
  const button = (primary: boolean) => waiting ? (
    <div className="deliver">{unchecked || own || apart ? <div className="acts"><button className={primary ? "you" : ""} disabled={busy} onClick={() => tab.show()}>{T("交付…", "Deliver…")}</button></div> : plan.available
      ? <div className="acts"><button className={primary ? "you" : ""} disabled={busy} onClick={() => tab.show()}>
        {plan.kind === "land" ? T(`交付到 ${plan.details.branch}`, `Deliver to ${plan.details.branch}`) : plan.kind === "pull_request" ? T("开 Pull Request", "Open a pull request") : T("交付", "Deliver")}</button></div>
      : <p className="h">{T("现在还不能交付：", "Cannot be delivered yet: ")}{whyNot(plan)}</p>}</div>
  ) : null;
  const bare = plan !== null && project !== undefined && !unchecked && !apart && plan.kind !== "land" && (checks === checksOf(undefined) || (late !== null && late === commit));
  const dialog = open && filling && bare ? (
    <Dialog title={T("填验收命令", "Enter a check command")} onClose={() => { if (!busy) setFilling(false); }}>{form}</Dialog>
  ) : open && choosing && plan && unchecked ? (
    <Dialog title={T("交付", "Deliver")} onClose={() => { if (!busy) setChoosing(false); }}>
      <p>{T(`这个项目还没有验收命令，合入 ${plan.details.branch} 前没有东西能检查它。`, `This project has no check command yet, so nothing would test the result before it goes into ${plan.details.branch}.`)}</p>
      {form}
      <div className="offer"><b>{T("没有测试？", "No tests?")}</b>
        <p>{T(`把结果放到 ${plan.details.path} 的新分支 ${unchecked.branch}。${plan.details.branch} 不变，要不要合并由你决定。`, `Put the result on the new branch ${unchecked.branch} of ${plan.details.path}. ${plan.details.branch} stays as it is, and merging is up to you.`)}</p>
        <div className="acts"><button type="button" disabled={busy} onClick={aside}>{T("不检查，放到新分支", "Unchecked, on a new branch")}</button></div></div>
    </Dialog>
  ) : open && choosing && PHONE && (own || apart) ? <Dialog title={T("要先登录", "Sign in first")} onClose={() => setChoosing(false)}><p>{T(`先在电脑上登录 ${plan!.details.host ?? "GitHub"}，再从手机交付。`, `Sign in to ${plan!.details.host ?? "GitHub"} on the computer first, then deliver from the phone.`)}</p></Dialog>
  : open && choosing && own ? (
    <Dialog title={T("登录后才能推送", "Sign in to push")} onClose={() => { if (!busy) setChoosing(false); }}>
      <p>{T(`${plan!.details.host} 要登录才收。填一个能写这个仓库的访问令牌，保存后会接着推。`, `${plan!.details.host} takes it only from someone who is signed in. Enter an access token that may write to this repository; the push goes on once it is saved.`)}</p>
      {denied === "auth_failed" && <p className="err">{T("现在用的令牌没有被接受：填错了、过期了，或者没有写权限。", "The token in use was not accepted: it is wrong, has expired, or may not write.")}</p>}
      <TokenForm url={own.address} onSaved={() => { setChoosing(false); push(); }} />
    </Dialog>
  ) : open && choosing && apart ? <Connections onClose={() => { setChoosing(false); deliverySettings.dispatchEvent(new Event("change")); }} /> : null;
  // Before anything leaves, its changes are on screen; the button there is the one that sends it.
  const into = plan?.kind === "land" ? T(`交付到 ${plan.details.branch}`, `Deliver to ${plan.details.branch}`) : T("交付", "Deliver");
  const hand: Handover | null = open && plan && (waiting || busy) ? {
    title: into, commit, sentence: unchecked ? T(`这个项目还没有验收命令，合入 ${plan.details.branch} 前没有东西能检查它。`, `This project has no check command yet, so nothing would test the result before it goes into ${plan.details.branch}.`) : own ? T(`把结果推到 ${own.address} 的新分支 ${own.branch}。${own.base} 不变，要不要合并由你在那边决定。`, `Pushes the result to the new branch ${own.branch} of ${own.address}. ${own.base} stays as it is, and merging is up to you there.`)
      : apart ? T(`要先连接 ${plan.details.host === "github.com" ? "GitHub" : plan.details.host}，才能把结果推到 ${plan.details.repository} 并开 Pull Request。`, `Connect ${plan.details.host === "github.com" ? "GitHub" : plan.details.host} first: then the result can be pushed to ${plan.details.repository} and proposed as a pull request.`) : sentence(plan),
    act: unchecked ? T("交付…", "Deliver…") : own ? T("推到新分支", "Push to the new branch") : apart ? T("去连接", "Connect") : plan.kind === "land" ? T(`合入 ${plan.details.branch}`, `Merge into ${plan.details.branch}`) : plan.kind === "pull_request" ? T("开 Pull Request", "Open a pull request") : into,
    going: busy ? STEP[step] ? T(...STEP[step]!) : T("正在交付…", "Delivering…") : null, go: unchecked || apart ? () => setChoosing(true) : own ? push : deliver,
    ...(bare ? { bare: checks === checksOf(undefined) ? { text: bareText(plan), fill: PHONE ? undefined : () => setFilling(true) } : { text: bareText(plan, true) } } : {}),
  } : null;
  return { several: false, held: false, hand, going: busy && open, waiting: waiting && (plan.available || unchecked !== null || own !== null || apart), button, dialog,
    delivered: !waiting && plan?.last ? { at: plan.last.at, text: deliveredText(plan)! } : undefined };
}
