import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { AgentMark } from "./Agent";
import { AgentSignIn } from "./AgentSignIn";
import { Offers } from "./Start";
import { ItemActions, agentName, itemDetail, pausedText, type Desk, Reviewing } from "./Actions";
import { api, q, type ApiError } from "./api";
import { plainTitle } from "./taskTalk";
import { Child, whyMe, withSendBack } from "./Child";
import { Conversations } from "./Side";
import { keep, useSame } from "./same";
import { State } from "./State";
import { PHONE } from "./frame";
import { T, clock, shortClock, lang } from "./i18n";
import { inboxKey } from "./flow";
import { activity, elsewhere, headline, nameAt, outOfQuota, plannerAway } from "./model";
import { NoPlanner, plannersToBe } from "./NoPlanner";
import { arrived, keyFor, placeOf } from "./drafts";
import { draftSent, moveDraft, sending, setDraft, useDraft, useSending } from "./useDraft";
import { Adding, Attached } from "./Attached";
import { MOST_FILES, allThere, dropped, filesNote, pasted } from "./attach";
import { addFiles, filesSent, moveFiles, removeFile, useFiles } from "./useFiles";
import type { Conversation, Entity, Feed, FeedCard, FeedState, InboxItem, Level, TurnStop } from "./types";
import { Outputs, Said } from "./Files";
import { fromLines } from "./Project";
import { TaskTree, useFresh, type Folds } from "./Tree";
import { arrange, before, linesOf, names, past, type Place, grown } from "./taskTree";
import { Choice, type Stop } from "./Dial";
import { bring, follows, type Sought } from "./found";
import type { useEvents } from "./Lines";
import { isRefused, signInNeed } from "./signIn";
import { Agreement, LevelChoice, SendButton, agreeFirst, usePermission } from "./Permission";
import { sending as sendingWith, within } from "./permissionText";
import { Dialog, Icon, Prose, useAct, useCopy, useSay } from "./ui";
import type { IconName } from "./icons";
import { type Entry, Menu, Opens, Select, Tip, sure } from "./controls";

export type ChatMode = "side" | "full" | "off";

const autonomyStops = (): Stop[] => [
  { value: "suggest", name: T("先问我", "Ask me first"), hint: T("先给你看计划，你同意才开始；做完也由你批准。", "Shows you the plan and starts once you agree; you approve the results too.") },
  { value: "semi", name: T("半自动", "Semi-auto"), hint: T("自己开始、自己审查。有风险的改动才来问你。", "Starts and reviews by itself. Only risky changes come to you.") },
  { value: "full", name: T("全自动", "Full auto"), warn: true, hint: T("全程自己决定，适合你不在的时候。撤不回的事仍会先问你。", "Decides everything itself, for when you are away. What cannot be undone is still asked first.") }];

function useFeed(conversationId: string | null, tick: number, onGone: () => void) {
  const [feed, setFeed] = useState<{ id: string; cards: FeedCard[]; state: FeedState; view: Conversation; whole: boolean } | null>(null);
  const at = useRef<{ id: string | null; seq: number; busy: boolean; again: boolean }>({ id: null, seq: 0, busy: false, again: false });
  const gone = useRef(onGone);
  gone.current = onGone;
  const read = useCallback(async () => {
    const here = at.current;
    if (!here.id) return;
    if (here.busy) { here.again = true; return; }
    here.busy = true;
    try {
      for (let more = true; more;) {
        const page = await api<Feed>(`/api/live/conversations/${q(here.id)}/feed?after_seq=${here.seq}`);
        if (at.current !== here) return;
        here.seq = page.next_seq;
        more = page.more;
        setFeed((old) => {
          const known = old?.id === here.id ? old.cards : [];
          return keep(old, { id: here.id!, state: page.state, view: page.conversation, whole: !page.more, cards: grown(known, Boolean(old?.whole), page.cards) });
        });
      }
    } catch (err) {
      // Its project was deleted and opened anew under the same name: a start would go nowhere. Anything else is read again at the next refresh.
      if ((err as ApiError).status === 404 && at.current === here) gone.current();
    } finally {
      here.busy = false;
      if (here.again) { here.again = false; void read(); }
    }
  }, []);
  useEffect(() => {
    if (at.current.id !== conversationId) at.current = { id: conversationId, seq: 0, busy: false, again: false };
    void read();
  }, [conversationId, tick, read]);
  return { feed: feed && feed.id === conversationId ? feed : null, read };
}

const agentOf = (desk: Desk, id: string | null | undefined): Entity | undefined => desk.entities.find((e) => (e.agent_id ?? e.id) === id || e.brain_id === id);

function CopyText({ text }: { text: string }) {
  const copy = useCopy();
  return <button className="ghost" title={T("复制", "Copy")} aria-label={T("复制这条回复", "Copy this reply")}
    onClick={() => void copy(text)}><Icon name="copy" /></button>;
}

const NOTE: Partial<Record<string, IconName>> = {
  run_started: "play", tasks_dispatched: "play", accepted: "check", explored: "check", restored: "check", cancelled: "close", undone: "back", review_ready: "flag", sent_back: "back", plan_rejected: "back",
  task_failed: "warn", merge_conflict: "warn", needs_decision: "flag", escalated: "flag", scope_override: "check", paused: "pause", resumed: "play", reopened: "play",
  closing_check: "flag", closing_check_failed: "warn", run_aborted: "close", turn_stopped: "close", pr_opened: "branch", pr_failed: "warn",
};

/** The tasks of a batch that are not in its result; the undone ones are counted among the cancelled. */
const leftOut = ({ cancelled, undone = 0 }: NonNullable<FeedCard["counts"]>) => [undone > 0 && T(`，${undone} 个撤销`, `, ${undone} undone`), cancelled > undone && T(`，${cancelled - undone} 个取消`, `, ${cancelled - undone} cancelled`)].filter(Boolean).join("");
const checkNames = (card: FeedCard) => names(card).join(", ");

/** Ends a batch whose closing check failed, with the reason that is kept with it. */
function Finish({ runId, desk, onDone }: { runId: string; desk: Desk; onDone: () => Promise<unknown> }) {
  const { busy, act } = useAct();
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState("");
  if (PHONE) return null;
  if (!asking) return <div className="acts"><button onClick={() => setAsking(true)}>{T("仍然算完成", "Count it as finished")}</button></div>;
  return <form className="inline" onSubmit={(e) => { e.preventDefault(); void act(async () => {
    await api(`/api/live/runs/${q(runId)}/finish`, "POST", { project_id: desk.projectId, reason: reason.trim() });
    await onDone();
  }); }}>
    <textarea autoFocus maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} aria-label={T("为什么仍然算完成", "Why it still counts as finished")} placeholder={T("为什么可以不管这次失败？", "Why can this failure be ignored?")} />
    <div className="acts"><button disabled={busy || !reason.trim()}>{T("仍然算完成", "Count it as finished")}</button>
      <button type="button" className="ghost" onClick={() => setAsking(false)}>{T("取消", "Cancel")}</button></div></form>;
}

/** What there is to say about a stop beyond what the talk shows by itself. */
const stopNote = (state: TurnStop): string => ({
  stopping: "", stopped: "", idle: "",
  away: T("规划者那台电脑现在连不上，连上后就停", "The orchestrator's computer cannot be reached now; it stops once that is back"),
  too_old: T("规划者那台电脑上的 BrainSwat 太旧，停不了它，它会做完这一轮", "BrainSwat on the orchestrator's computer is too old to stop it; it finishes this turn"),
  own_session: T("规划者是你自己开的会话，要在那个窗口里停", "The orchestrator is a session that you opened yourself; stop it in that window"),
  other_work: T("规划者这一轮还在管别的批次，它会做完这一轮", "The orchestrator's turn is about other batches too; it finishes this turn"),
})[state];

interface CardProps {
  card: FeedCard; tree?: React.ReactNode; begun?: boolean; named: boolean; desk: Desk; planner: Entity | undefined; started: boolean; onStart: (card: FeedCard) => void; finish?: React.ReactNode;
  /** The language and the day, in which its words and its time are written. */ written: string;
}
/** A talk has hundreds of cards, and it is drawn again with every step an agent takes. Of the desk a card uses only what is
 *  compared here, and `openTask`, which stays the same function. */
const sameCard = (a: CardProps, b: CardProps): boolean => a.desk.entities === b.desk.entities && a.desk.ws.state === b.desk.ws.state && a.desk.projectId === b.desk.projectId
  && (Object.keys(b) as (keyof CardProps)[]).every((key) => key === "desk" || a[key] === b[key]);
/** One card of the talk, or the tree of a batch in its place. */
const CardBody = memo(function CardBody({ card, tree, begun, named, desk, planner, onStart, started, finish }: CardProps) {
  const task = card.task;
  const link = task && <button className="link" onClick={() => desk.openTask(task.task_id)}>{plainTitle(task.title ?? task.task_id)}</button>;
  const note = (text: React.ReactNode, tone = "") => <div className={`note ${tone}`} aria-live="off"><Icon name={NOTE[card.kind] ?? "flag"} /><span>{text}</span><time>{clock(card.at)}</time></div>;
  // The conversation may have changed hands: what was said stays with who said it.
  const who = card.brain_id ? agentOf(desk, card.brain_id) : planner;
  const from = <div className="who"><AgentMark small entity={who} /><b>{who?.name ?? (agentName(desk, card.brain_id) || T("规划者", "Orchestrator"))}</b><time>{clock(card.at)}</time></div>;
  switch (card.kind) {
    case "operator_message": return <div className="m me">{card.attached ? <><Attached files={card.attached} />{card.text && <p>{card.text}</p>}</> : card.text}</div>;
    case "brain_reply": {
      // It has answered in this turn already: what it says last only repeats that, so it folds in with the steps.
      const again = Boolean(card.turn?.after_reply);
      const steps = [...card.turn?.steps ?? [], ...again && card.text ? [card.text] : []];
      const count = Math.max(card.turn?.count ?? 0, 1);
      const work = !!steps.length && <details className="steps"><summary>{T(`过程，${count} 步`, `Worked through ${count} ${count === 1 ? "step" : "steps"}`)}</summary><ol>{steps.map((s, i) => <li key={i}><Prose text={s} /></li>)}</ol></details>;
      if (again || (card.turn && !card.text)) return work && <div className="m it">{work}</div>;
      return <div className="m it">{named && from}{work}
        <Said text={card.text ?? ""} source={{ projectId: desk.projectId }} />
        {card.proposal && !card.proposal.run_id && !started && <div className="done"><b>{card.proposal.title || T("建议这样做", "Suggested work")}</b><Prose text={card.proposal.goal ?? ""} />
          {card.proposal.startable && <div className="acts"><button className="pri" onClick={() => onStart(card)}>{T("照这个开工", "Start this")}</button></div>}</div>}
        <div className="tools"><CopyText text={card.text ?? ""} /><time>{clock(card.at)}</time></div>
      </div>;
    }
    case "run_started": if (card.direct) return null; // the words of the operator are on the card of the task itself
      return card.started_by === "operator" && !card.from_message_id
      ? <><div className="m me">{card.goal}</div>{!begun && note(T("开始了，规划者在拆任务", "Started: the orchestrator splits it into tasks"), "run")}</>
      : note(T("开始了，规划者在拆任务", "Started: the orchestrator splits it into tasks"), "run");
    case "tasks_dispatched": if (card.by === "operator" && !card.text) return note(<>{T("再做一次：", "Doing it again: ")}<button className="link" onClick={() => desk.openTask(card.tasks![0]!.task_id)}>{plainTitle(card.tasks![0]!.title ?? card.tasks![0]!.task_id)}</button></>, "run");
      if (card.by === "operator") return <><div className="m me"><small>{T(`交给 ${agentName(desk, card.tasks![0]!.target_agent)}`, `To ${agentName(desk, card.tasks![0]!.target_agent)}`)}</small>{card.text}{card.truncated && "…"}</div>
        {tree ?? note(<>{T("再做一次：", "Doing it again: ")}<button className="link" onClick={() => desk.openTask(card.tasks![0]!.task_id)}>{plainTitle(card.tasks![0]!.title ?? card.tasks![0]!.task_id)}</button></>, "run")}</>;
      return tree;
    case "plan_proposed": return tree;
    case "accepted": case "explored": return note(<>{T("通过验收", "Accepted")}{card.kind === "accepted" && T("并合入", " and merged")}{T("：", ": ")}{card.tasks!.map((t, i) => <span key={t.task_id}>{i > 0 && T("、", ", ")}<button className="link" onClick={() => desk.openTask(t.task_id)}>{plainTitle(t.title ?? t.task_id)}</button></span>)}</>, "ok");
    case "undone": case "restored": return note(<>{card.kind === "undone" ? T("已撤销：", "Undone: ") : T("放回来了：", "Put back: ")}{linesOf(card).map((t, i) => <span key={t.task_id}>{i > 0 && T("、", ", ")}<button className="link" onClick={() => desk.openTask(t.task_id)}>{plainTitle(t.title ?? t.task_id)}</button></span>)}</>);
    case "cancelled": return note(T(`取消了 ${card.tasks!.length} 个任务`, `${card.tasks!.length} cancelled`));
    case "review_ready": return note(<>{agentName(desk, task?.target_agent)} {T("做完了", "finished")} {link}{T("，等审查", ", to be reviewed")}</>, "run");
    case "sent_back": return note(<>{T("打回重做：", "Sent back: ")}{link}{card.feedback && <small>{card.feedback}</small>}</>, "wait");
    case "plan_rejected": return note(<>{T("计划被退回", "Plan sent back")}<small>{card.feedback}</small></>, "wait");
    case "task_failed": return note(<>{T("没做成：", "Failed: ")}{link}{!!checkNames(card) && <small>{T("没过的检查：", "Failed checks: ")}{checkNames(card)}</small>}</>, "wait");
    case "merge_conflict": return note(<>{T("合入时冲突：", "Merge conflict: ")}{link}</>, "wait");
    case "needs_decision": case "escalated": return note(<>{T("交给你决定：", "Handed to you: ")}{link}</>);
    case "scope_override": return note(<>{T("同意了范围以外的改动：", "Changes outside its scope were allowed: ")}{link}{Boolean(card.files?.length) && <small>{card.files!.join(T("、", ", "))}</small>}</>);
    case "planner_changed": return note(T(`规划者换成 ${who?.name ?? agentName(desk, card.brain_id)}，前面聊的它都知道`, `${who?.name ?? agentName(desk, card.brain_id)} plans from here on and knows what was said before`));
    case "turn_stopped": return note(T("你让规划者停下了", "You stopped the orchestrator"));
    case "paused": return note(<>{T("这一批暂停了", "This batch was paused")}<small>{pausedText(card.summary)}</small></>, "wait");
    case "resumed": case "reopened": return note(T("继续了", "Resumed"), "run");
    case "closing_check": return note(T("正在做收尾检查", "Running the closing check"), "run");
    case "closing_check_failed": return <>{note(<>{T("收尾检查没通过", "The closing check failed")}<small>{checkNames(card)}</small></>, "wait")}{finish}</>;
    case "run_completed": {
      const n = card.counts;
      const none = Boolean(n && !n.accepted && n.failed);
      return <div className={none ? "m ask" : "m done"} aria-live="off"><b><Icon name={none ? "warn" : "check"} />{none ? T("这一批没做成", "This batch did not succeed") : T("这一批做完了", "This batch is finished")}</b>
        {n && <p>{T(`${n.accepted} 个任务合入`, `${n.accepted} merged`)}{n.failed > 0 && T(`，${n.failed} 个没做成`, `, ${n.failed} failed`)}{leftOut(n)}</p>}{card.run_id && <Outputs projectId={desk.projectId} runId={card.run_id} />}</div>;
    }
    case "run_aborted": return note(<>{T("这一批停止了", "This batch was stopped")}{card.reason !== "Cancelled in Topology Studio" && <small>{card.reason}</small>}</>);
    case "milestone_report": {
      const n = card.counts;
      return <div className="m done"><b>{n && <Icon name={n.accepted || !n.failed ? "check" : "warn"} />}{card.title}</b>
        {n && n.failed + n.cancelled > 0 && <p>{T(`${n.accepted} 个任务合入`, `${n.accepted} merged`)}{n.failed > 0 && T(`，${n.failed} 个没做成`, `, ${n.failed} failed`)}{leftOut(n)}</p>}
        <Said text={card.text ?? ""} source={{ projectId: desk.projectId }} />{n && card.run_id && <Outputs projectId={desk.projectId} runId={card.run_id} />}</div>;
    }
    case "pr_opened": return note(<>{card.pr_url ? <a href={card.pr_url} target="_blank" rel="noopener noreferrer">Pull request #{card.pr_number}</a> : `Pull request #${card.pr_number}`}</>, "ok");
    case "pr_failed": return note(<>{T("没能开出 Pull Request", "The pull request could not be opened")}<small>{card.reason}</small></>, "wait");
    default: return card.summary ? note(card.summary) : null;
  }
}, sameCard);

/** What this conversation alone does differently: who may work, and how the work is checked. */
function Options({ view, desk, reload, onClose }: { view: Conversation; desk: Desk; reload: () => Promise<void>; onClose: () => void }) {
  const { busy, act } = useAct();
  const agents = desk.entities.filter((e) => e.kind === "agent");
  const every = agents.map((e) => e.agent_id ?? e.id);
  const [only, setOnly] = useState<string[]>(view.allowed_agents?.length ? view.allowed_agents : every);
  const old = (view.verification ?? []).map((c) => c.cmd).join("\n");
  const [checks, setChecks] = useState(old);
  return <Dialog title={T("这个对话的设置", "Settings of this conversation")} onClose={onClose}><form onSubmit={(e) => { e.preventDefault(); void act(async () => {
    await api(`/api/live/conversations/${q(view.conversation_id)}`, "PATCH", { allowed_agents: every.every((id) => only.includes(id)) ? [] : only, verification: fromLines(checks, view.verification ?? []) });
    await reload(); onClose();
  }); }}>
    <h3>{T("谁可以做", "Who may work on it")}</h3>
    {agents.map((e) => { const id = e.agent_id ?? e.id; return <label key={id} className="o"><input type="checkbox" checked={only.includes(id)} onChange={() => setOnly((now) => (now.includes(id) ? now.filter((x) => x !== id) : [...now, id]))} /><span>{e.name}</span></label>; })}
    <h3>{T("验收命令", "Check commands")}</h3>
    <textarea className="mono" rows={3} value={checks} onChange={(e) => setChecks(e.target.value)} aria-label={T("验收命令", "Check commands")} placeholder={(desk.ws.snap.projects.find((p) => p.project_id === desk.projectId)?.config.default_verification_commands ?? []).map((c) => c.cmd).join("\n")} />
    <p className="h">{T("每行一条。不填就用项目的。从下一批任务开始生效。", "One per line. Empty uses the project's. Applies from the next batch.")}</p>
    <div className="acts"><button className="pri" disabled={busy || !only.length}>{T("保存", "Save")}</button><button type="button" className="ghost" onClick={onClose}>{T("取消", "Cancel")}</button></div></form></Dialog>;
}

const IDEAS: [string, string, string, string][] = [
  ["了解这个项目", "Explain this project", "用几句话说说这个项目是做什么的、怎么组织的。先不要派任务。", "Tell me in a few sentences what this project does and how it is organised. Do not hand out tasks yet."],
  ["修好失败的测试", "Fix failing tests", "跑一遍测试，找出失败的原因并修好。", "Run the tests, find out why any fail, and fix them."],
  ["给没有测试的代码补测试", "Add missing tests", "找出没有测试覆盖的重要代码，补上测试。", "Find important code that has no tests and add some."],
];

/** The sign-in of the agent an item is about, when that is what stopped it. */
function Refused({ item, desk }: { item: InboxItem; desk: Desk }) {
  const id = item.agent_id ?? agentOf(desk, item.brain_id)?.agent_id ?? item.brain_id;
  const need = isRefused(item) && signInNeed(desk.ws.snap.workers.find((w) => w.agent_id === id), desk.ws.nodes, [item]);
  return need ? <AgentSignIn cli={need.cli} node={need.node} refused={need.refused} refresh={desk.refresh} told /> : null;
}

const WRITES = ["worktree-rw", "read-write"];
/** Agents whose line lets them change the project, for a conversation the server has not seen yet. */
function writers(desk: Desk, canvasId: string): string[] {
  const edges = desk.ws.state.canvases.find((c) => c.id === canvasId)?.edges.filter((e) => WRITES.includes(e.permission)) ?? [];
  return desk.entities.filter((e) => e.kind === "agent" && edges.some((x) => x.source === e.id || x.target === e.id)).map((e) => e.agent_id ?? e.id);
}

/** Chosen for the next message, in the conversation at this place and in no other: who gets it, what that agent may do (null is
 *  the usual for changing code), who plans, and whether it is being asked if the work may go without checks. */
interface Choice { place: string; worker?: string | null; level?: Level | null; planner?: string | null; unchecked?: boolean }

export function Chat({ desk: outer, tick, mode, setMode, planners, conversations, current, setCurrent, reload, primaryItem, mention, onMentioned, delivery, delivered, canvasId, settling, events, lit, start, small, child, openChild, onTall, sought, onSought }: {
  desk: Desk; tick: number; mode: ChatMode; setMode: (mode: ChatMode) => void; planners: Entity[]; canvasId: string;
  conversations: Conversation[]; current: string | null; setCurrent: (id: string | null, from?: string | null) => void; reload: () => Promise<void>;
  primaryItem: InboxItem | null; mention: { path: string } | null; onMentioned: () => void; delivery: React.ReactNode;
  onTall: (px: number) => void; // how much of the canvas the box in the middle takes
  settling: boolean; // the team of a project opened just now is still being set up
  delivered?: { at: string; text: string }; // where the result went last
  start: boolean; small: boolean; // nothing is open yet: the box stands in the middle of the canvas; a phone has no sidebar
  child: string | null; openChild: (taskId: string | null) => void; // the task of this conversation that is open as a conversation of its own
  sought: Sought | null; onSought: () => void; // found by a search: to be brought into sight
  events: ReturnType<typeof useEvents>; lit: boolean; // what happened just now, and whether the lights of the steps run here
}) {
  const { feed, read } = useFeed(current, tick, () => setCurrent(null));
  const openTask = useSame((id: string) => {
    const own = conversations.find((c) => c.conversation_id === current)?.run_ids ?? [];
    if (outer.ws.snap.snapshot?.runs.some((r) => own.includes(r.run_id) && r.tasks.some((t) => t.task_id === id))) openChild(id); else outer.openTask(id);
  });
  const desk: Desk = { ...outer, openTask };
  const pick = (id: string | null) => { openChild(null); setCurrent(id); };
  const spot = placeOf(outer.projectId, current); // where the box is: what is typed and chosen in it belongs there
  const onScreen = useRef(spot);
  onScreen.current = spot;
  const draft = useDraft(spot);
  const onTheWay = useSending(spot);
  const files = useFiles(spot);
  const [choice, setChoice] = useState<Choice>({ place: spot });
  const { worker = null, level = null, planner: chosen = null, unchecked = false } = choice.place === spot ? choice : {};
  const choose = (next: Omit<Choice, "place">) => setChoice((old) => ({ ...(old.place === spot ? old : {}), ...next, place: spot }));
  const { busy, act } = useAct();
  const say = useSay();
  useEffect(() => { // a file to be changed: its name goes into the message
    if (!mention) return;
    onMentioned();
    setDraft(spot, (now) => `${now}${now && !/\s$/.test(now) ? " " : ""}@${mention.path} `);
    setTimeout(() => { const el = input.current; el?.focus(); el?.setSelectionRange(el.value.length, el.value.length); });
  }, [mention]);
  const [autonomy, setAutonomy] = useState("semi");
  const [startedFrom, setStartedFrom] = useState<string[]>([]);
  const log = useRef<HTMLDivElement>(null);
  const box = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!start || !box.current) return;
    const watch = new ResizeObserver(([seen]) => onTall(Math.ceil(seen!.contentRect.height / 40) * 40));
    watch.observe(box.current);
    return () => watch.disconnect();
  }, [start]);
  const input = useRef<HTMLTextAreaElement>(null);
  const chooser = useRef<HTMLInputElement>(null);
  const stuck = useRef(true);
  const seen = useRef(0); // how far down it was scrolled last, by hand or from here
  const toEnd = (el: HTMLElement) => { el.scrollTop = el.scrollHeight; seen.current = el.scrollTop; };
  const view = conversations.find((c) => c.conversation_id === current) ?? feed?.view;
  const childTask = child ? outer.ws.snap.snapshot?.runs.flatMap((r) => r.tasks).find((t) => t.task_id === child) : undefined;
  const [below, setBelow] = useState(false); // scrolled up: there is newer text below
  const [opens, setOpens] = useState<Record<string, boolean>>({});
  const folds: Folds = { is: opens, set: (key, on) => {
    setOpens((old) => ({ ...old, [key]: on }));
    if (on) stuck.current = false; // what was opened stays where it is
  } };
  const cards = feed?.cards;
  const places = useMemo(() => arrange(cards ?? []), [cards]);
  const older = past(places, outer.ws.snap.snapshot?.runs ?? []);
  const fresh = useFresh(current, feed?.whole ? places.flatMap((p) => p.tree?.branches.map((b) => b.id) ?? []) : null, tick);
  const glide = (go: (behavior: ScrollBehavior) => void) => { stuck.current = false; go(window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth"); };
  const lead = planners.find((p) => p.brain_id === chosen)
    ?? planners.find((p) => !outOfQuota(desk.ws.brains.find((b) => b.brain_id === p.brain_id))) ?? planners[0];
  const running = Boolean(view?.active_run_id);
  // Another planner takes the conversation over with the next message, not when it is picked; also when its own one was removed.
  const removed = desk.ws.brains.some((b) => b.brain_id === view?.brain_id && b.stood_down);
  const own = view && agentOf(desk, view.brain_id);
  const gone = removed || outer.ws.snap.workers.some((w) => own && w.agent_id === (own.agent_id ?? own.id) && w.node_status !== "ONLINE");
  const held = running && !gone; // a batch stays with its planner while that is there
  const next = chosen || (removed ? lead?.brain_id : null);
  const coming = !PHONE && current && next && view && !view.legacy && !held && next !== view.brain_id ? planners.find((p) => p.brain_id === next) : undefined;
  const planner = coming ?? ((view && agentOf(desk, view.brain_id)) || lead);
  const away = outer.ws.snap.workers.find((w) => planner && w.agent_id === (planner.agent_id ?? planner.id) && w.node_status !== "ONLINE"); // its computer is not there
  const plannerName = planner?.name ?? T("规划者", "Orchestrator");
  const plannerId = lead?.brain_id ?? null;
  const [options, setOptions] = useState(false);
  const [all, setAll] = useState(false);
  // Its planner that stopped comes first, then what this conversation's own batches wait for.
  const mine = (item: InboxItem) => (item.kind === "brain_stalled" && item.brain_id === (view?.brain_id ?? lead?.brain_id) ? 2 : Number(Boolean(item.run_id && view?.run_ids.includes(item.run_id))));
  const items = desk.ws.inbox.filter((item) => item.kind !== "brain_message" || item.conversation_id !== current).sort((a, b) => mine(b) - mine(a));
  const unread = desk.ws.inbox.find((item) => item.kind === "brain_message" && item.conversation_id === current);
  const plansAs = (p: Entity) => { const name = nameAt(p.name, elsewhere(outer.ws.snap.workers.find((w) => w.agent_id === (p.agent_id ?? p.id))?.node_id, outer.ws.nodes)); return T(`${name} · 规划`, `${name} · orchestrates`); };
  const others = planners.filter((p) => p !== planner && !(PHONE && current)).map((p) => <option key={p.id} value={`p:${p.brain_id}`}>{plansAs(p)}</option>);
  const hands = PHONE ? [] : current && (feed || !worker) ? feed?.state.direct_agents ?? [] : writers(outer, canvasId);
  const to = worker && hands.includes(worker) ? worker : null;
  const permission = usePermission(to, outer);
  const auto = within(permission, "edit_net");
  const plan = sendingWith(permission, agentName(desk, to), level, auto);
  const nobody = plannerId ? null : plannersToBe(outer.entities.filter((e) => e.kind === "agent"), outer.ws.snap.workers);
  const settled = nobody && (nobody.known || !settling); // while the team is set up, that is what the page says
  const offline = (id: string) => !outer.ws.snap.workers.some((w) => w.agent_id === id && w.node_status === "ONLINE");
  const about = filesNote(files, to && agentName(desk, to), plannerName, desk.ws.brains.find((b) => b.brain_id === planner?.brain_id)?.files);
  const add = (more: File[]) => {
    if (more.length && addFiles(outer.projectId, spot, more)) say(T(`一条消息最多带 ${MOST_FILES} 个文件`, `A message takes at most ${MOST_FILES} files`), true);
    input.current?.focus();
  };
  const brain = feed?.state.brain;
  const run = feed?.state.run as (FeedState["run"] & { can_finish?: boolean }) | undefined;
  const unfinished = run?.can_finish ? run.run_id : null;
  const failedCheck = unfinished ? feed!.cards.filter((c) => c.kind === "closing_check_failed" && c.run_id === unfinished).at(-1) : undefined;
  // No new step for minutes usually means the planner's CLI cannot reach its provider: say so instead of "thinking".
  const step = brain?.turn_here ? `${current} ${brain.steps?.steps.length ?? 0} ${brain.steps?.steps.at(-1) ?? ""}` : "";
  const since = useRef({ step, at: Date.now() });
  if (since.current.step !== step) since.current = { step, at: Date.now() };
  const quiet = step ? Math.floor((Date.now() - since.current.at) / 60_000) : 0; // drawn again by the 10 s poll

  useEffect(() => { if (view) setAutonomy(view.autonomy); }, [view?.conversation_id, view?.autonomy]);
  useEffect(() => { stuck.current = current !== null; if (!current && log.current) log.current.scrollTop = 0; setBelow(false); }, [current, desk.projectId]);
  // The box grows with what is typed, up to a third of the window.
  useLayoutEffect(() => { const el = input.current; if (el) { el.style.height = "auto"; el.style.height = `${Math.min(el.scrollHeight, window.innerHeight / 3)}px`; } }, [draft, mode, child, lang]);
  useEffect(() => { if (stuck.current && log.current) toEnd(log.current); }, [feed, tick, items.length, mode, child, lang, files.length, about?.text]);
  // What a result brings along (files, pictures, the button to deliver) is read after it and makes the talk longer still.
  useEffect(() => {
    const el = log.current;
    if (!el) return;
    const follow = () => { if (stuck.current) toEnd(el); };
    const grown = new MutationObserver(follow);
    grown.observe(el, { childList: true, subtree: true });
    el.addEventListener("load", follow, true);
    return () => { grown.disconnect(); el.removeEventListener("load", follow, true); };
  }, [child]);

  // Files may be dropped anywhere on the page: it must never leave for one of them. In the Windows program the window takes a
  // drop before the page does, to open a folder.
  const takes = useRef<((data: DataTransfer) => void) | null>(null);
  takes.current = mode === "off" || child ? null : (data) => {
    const { files: found, folders } = dropped(data);
    if (folders) say(T("文件夹放不进消息，请把里面的文件拖进来", "A folder cannot go into a message; drop the files in it"), true);
    add(found);
  };
  const [over, setOver] = useState(false);
  useEffect(() => {
    let left: ReturnType<typeof setTimeout>;
    const move = (e: DragEvent) => {
      if (!e.dataTransfer?.types.includes("Files")) return;
      e.preventDefault();
      e.dataTransfer.dropEffect = takes.current ? "copy" : "none";
      setOver(Boolean(takes.current));
      clearTimeout(left);
      left = setTimeout(() => setOver(false), 200); // it says so again and again while something is held over the page
    };
    const drop = (e: DragEvent) => {
      if (!e.dataTransfer?.types.includes("Files")) return;
      e.preventDefault();
      clearTimeout(left);
      setOver(false);
      takes.current?.(e.dataTransfer);
    };
    addEventListener("dragover", move);
    addEventListener("drop", drop);
    return () => { clearTimeout(left); removeEventListener("dragover", move); removeEventListener("drop", drop); };
  }, []);
  // Only when the talk is there as a whole: what arrives later would push the place away.
  const target = sought?.hit.conversation_id === current && feed?.whole && !child ? sought : null;
  const foundCard = target && feed!.cards.find((c) => (target.hit.message_id ? c.message_id === target.hit.message_id : c.seq === target.hit.seq));
  const foundAt = foundCard && (places.find((p) => p.card.seq === foundCard.seq) ?? places.find((p) => p.card.kind === foundCard.kind && p.card.run_id === foundCard.run_id));
  useEffect(() => {
    if (!target || !log.current) return;
    const el = log.current.querySelector(".sought")?.nextElementSibling;
    if (el) { stuck.current = false; bring(log.current, el, target.words); }
    onSought();
  }, [target]);

  // A project just opened: the next thing to do is to say what it is for.
  const ready = Boolean(lead) && !current;
  useEffect(() => { if (ready && document.activeElement === document.body && !window.matchMedia("(pointer: coarse)").matches) input.current?.focus(); }, [ready, desk.projectId]);

  // Looking at the conversation is reading it: its unread message leaves the inbox.
  const readId = mode !== "off" && document.visibilityState === "visible" ? unread?.message_id : undefined;
  const { refresh } = desk;
  useEffect(() => {
    if (readId) void api(`/api/live/inbox/brain-messages/${q(readId)}/read`, "POST").then(refresh, () => undefined);
  }, [readId, refresh]);

  async function ensure(): Promise<string> {
    if (current && !view?.read_only) return current;
    const made = await api<Conversation>("/api/live/conversations", "POST", {
      project_id: desk.projectId, brain_id: plannerId, canvas_id: canvasId, autonomy,
    });
    return made.conversation_id;
  }

  /** `agreed`: pressed on the button that says so. Enter alone never agrees to anything. */
  const submit = (noChecks = false, agreed = false) => {
    const text = draft.trim();
    if (nobody) return; // the line above the box says why
    if (!text && !files.length) { input.current?.focus(); return; }
    if (onTheWay || !allThere(files) || about?.stops || (to && plan.blocked)) return;
    if (to && plan.agrees && !agreed) { say(agreeFirst()); return; }
    const checks = view?.verification?.length || desk.ws.snap.projects.find((p) => p.project_id === desk.projectId)?.config.default_verification_commands?.length;
    if (to && !checks && !noChecks) { choose({ unchecked: true }); return; }
    if (unchecked) choose({ unchecked: false });
    void act(() => sending(spot, async () => {
      const id = await ensure();
      const there = placeOf(desk.projectId, id); // the empty one has got its ID, and what belongs to it goes along
      const by = coming && { brain_id: coming.brain_id }; // the change and the message are one step
      const what = `${id} ${to} ${level} ${text}`;
      try {
        if (to) await api(`/api/live/conversations/${q(id)}/dispatch`, "POST", { agent_id: to, text, idempotency_key: keyFor(what), allow_empty_verification: noChecks, ...by, ...plan.body });
        else await api(`/api/live/conversations/${q(id)}/messages`, "POST", { text, file_ids: files.map((one) => one.file!.file_id), ...by });
      } catch (err) {
        moveDraft(spot, there);
        moveFiles(spot, there);
        setChoice((old) => (old.place === spot ? { ...old, place: there } : old));
        setCurrent(id, current); void reload();
        throw to ? new Error((err as Error).message.replaceAll(to, agentName(desk, to))) : err;
      }
      arrived(what);
      draftSent(spot, text);
      filesSent(files.map((one) => one.key));
      moveDraft(spot, there); // what was typed behind it meanwhile
      moveFiles(spot, there);
      setChoice((old) => (old.place === spot ? { place: there, planner: old.planner } : old));
      if (to) say(T(`已交给 ${agentName(desk, to)}`, `Given to ${agentName(desk, to)}`));
      if (onScreen.current === spot) stuck.current = true;
      setCurrent(id, current);
      await Promise.all([reload(), desk.refresh()]);
      await read();
    }));
  };
  const startProposal = useSame((card: FeedCard) => void act(async () => {
    await api(`/api/live/conversations/${q(current!)}/start`, "POST", { goal: "", from_message_id: card.message_id });
    setStartedFrom((old) => [...old, card.message_id!]);
    await Promise.all([reload(), desk.refresh()]);
  }));
  const changeAutonomy = (value: string) => {
    setAutonomy(value);
    if (current && view && !view.read_only) {
      void act(async () => { await api(`/api/live/conversations/${q(current)}`, "PATCH", { autonomy: value }); await reload(); });
    }
  };
  const stop = async () => {
    const run = view?.active_run_id;
    if (!run || !(await sure({ title: T("停止这一批？", "Stop this batch?"), text: T("正在做的任务会取消，规划者也停下。已合入的留着。", "Tasks at work are cancelled and the orchestrator stops. What is merged stays."), act: T("停止", "Stop"), danger: true }))) return;
    void act(async () => {
      const { planner: left } = await api<{ planner: TurnStop }>(`/api/live/runs/${q(run)}/cancel`, "POST", { project_id: desk.projectId });
      say([T("这一批停止了", "This batch was stopped"), stopNote(left)].filter(Boolean).join(T("。", ". ")));
      await Promise.all([reload(), desk.refresh(), read()]);
    });
  };
  const stopAnswer = () => void act(async () => {
    const { state } = await api<{ state: TurnStop }>(`/api/live/conversations/${q(current!)}/stop-turn`, "POST");
    if (stopNote(state)) say(stopNote(state), state === "too_old");
    await read();
  });
  const ending = brain?.turn_stop === "stopping";

  const grow = mode === "full" ? T("收回侧栏，露出画布", "Back to the side") : T("展开对话，盖住画布", "Cover the canvas");
  const named = places.some((p) => p.card.kind === "planner_changed"); // with one orchestrator there is no question who speaks
  const upto = before(places, view?.active_run_id);
  const written = `${lang} ${new Date().toDateString()}`;
  const place = (p: Place) => (p === foundAt ? [<i key="sought" className="sought" hidden />, body(p)] : body(p));
  const body = ({ card, tree, begun }: Place) => <CardBody key={card.seq} written={written} card={card} begun={begun} named={named} desk={desk} planner={planner} onStart={startProposal} started={startedFrom.includes(card.message_id ?? "")}
      tree={tree && <TaskTree tree={tree} desk={desk} fresh={fresh} drawn={events.drawn} ended={events.ended} lit={lit} older={older.has(tree.key)} folds={folds}
        onAsk={() => glide((behavior) => log.current?.querySelector(".asks")?.scrollIntoView({ block: "center", behavior }))}
        onTop={(el) => glide((behavior) => log.current?.scrollTo({ top: el.offsetTop - 60, behavior }))} />}
      finish={card === failedCheck && <Finish key={unfinished} runId={unfinished!} desk={desk} onDone={() => Promise.all([reload(), desk.refresh(), read()])} />} />;
  const thinking = brain?.turn_here && <div className="m it" key="now"><p className="busy" aria-live="off">{ending ? T("正在停下…", "Stopping…") : activity(brain.steps?.steps.at(-1) ?? "") || T("正在想…", "Thinking…")}</p>{brain.turn_stop === "too_old" && feed?.cards.at(-1)?.kind === "run_aborted" && <p className="h">{T("这一批已经停了，规划者想完这一轮就停。", "The batch has stopped; the orchestrator stops when this turn ends.")}</p>}{quiet >= 2 && !ending && <p className="h">{T(`${quiet} 分钟没有新动静。一直这样的话，检查这台电脑的网络。`, `Nothing new for ${quiet} minutes. If it stays like this, check this computer's network.`)}</p>}</div>;
  // Beside the canvas it is folded with a button, where the one that brings it back will be; elsewhere from the menu.
  const aside = !small && mode !== "full", hide = T("收起对话", "Hide the chat");
  const more: (Entry | null)[] = [
    current && view && !view.read_only && !PHONE ? { id: "options", label: T("这个对话的设置", "Settings of this conversation"), hint: T("用谁、怎么验收", "Who works on it, how it is checked"), icon: <Icon name="classic" />, onPick: () => setOptions(true) } : null,
    aside ? null : { id: "hide", label: hide, icon: <Icon name="fold" />, onPick: () => setMode("off") }];
  return (
    <section id="chat" ref={box} className={start ? "begin" : mode === "full" ? "full" : mode === "off" ? "off" : ""} inert={mode === "off"} aria-label={T("对话", "Chat")}>
      <div id="talk">
        {!start && <header className="top">{child && <button type="button" className="ghost only" onClick={() => openChild(null)} aria-label={T("回到上一级对话", "Back to the conversation")} title={T("回到上一级对话", "Back to the conversation")}><Icon name="left" /></button>}
          <h2>{child && childTask ? <><span className="up">{view?.title || T("对话", "Conversation")} / </span>{plainTitle(childTask.title)}</> : view?.title || T("新对话", "New conversation")}</h2>
          {small && <Opens className="ghost only" label={T("所有对话", "All conversations")} face={<Icon name="history" />}>{(close) => <div className="talks"><Conversations all={conversations} current={current} pick={(id) => { pick(id); close(); }} desk={desk} reload={reload} /></div>}</Opens>}
          {small && <button type="button" className="ghost only" disabled={!current} onClick={() => pick(null)} aria-label={T("新对话", "New conversation")}><Icon name="pen" /></button>}
          <Tip text={`${grow}  Ctrl E`}><button type="button" className="ghost only enlarge" onClick={() => setMode(mode === "full" ? "side" : "full")} aria-label={grow}><Icon name={mode === "full" ? "shrink" : "grow"} /></button></Tip>
          {more.some(Boolean) && <Menu align="end" trigger={<button type="button" className="ghost only" aria-label={T("更多", "More")}><Icon name="more" /></button>} entries={more} />}
          {aside && <Tip text={`${hide}  Ctrl Alt B`}><button type="button" className="ghost only" onClick={() => setMode("off")} aria-label={hide}><Icon name="fold" /></button></Tip>}</header>}
        {start && <h1>{T("想做什么？", "What should we build?")}</h1>}
        {child && view ? <Child key={child} taskId={child} desk={outer} tick={tick} view={view} planner={plannerName} open={openChild} /> : <>
        <div id="log" ref={log} aria-live="polite" onScroll={(e) => { const el = e.currentTarget; const gap = el.scrollHeight - el.scrollTop - el.clientHeight; stuck.current = follows(stuck.current, seen.current, el); seen.current = el.scrollTop; setBelow(gap > 240); }}>
          {!current && lead && <div className="hello">{!start && <h2>{T("想做什么？", "What should we build?")}</h2>}
            <p>{T(`${lead.name} 会把目标拆成任务，分给画布上的 Agent 同时做。`, `${lead.name} splits a goal into tasks and hands them to the agents on the canvas to work in parallel.`)}</p>
            <div className="ideas">{IDEAS.map(([zh, en, askZh, askEn]) => <button key={en} onClick={() => { setDraft(spot, T(askZh, askEn)); input.current?.focus(); }}>{T(zh, en)}</button>)}</div>
            {small && conversations.length > 0 && <div className="recent"><p className="h">{T("最近的对话", "Recent conversations")}</p>{conversations.slice(0, 3).map((c) => <button key={c.conversation_id} className="link" onClick={() => pick(c.conversation_id)}>{c.title || T("没有标题", "Untitled")}<time>{shortClock(c.last_activity_at)}</time></button>)}</div>}
            <Offers projectId={desk.projectId} onJoined={desk.refresh} /></div>}
            {[...places.slice(0, upto).flatMap(place), thinking, ...places.slice(upto).flatMap(place)]}
          {running && brain && !brain.turn_here && !away && feed?.cards.at(-1)?.kind === "turn_stopped" && <div className="note"><Icon name="flag" /><span>{T("这一批还没完。说一句话，规划者就接着做。", "This batch is still open. Write to the orchestrator and it goes on.")}</span></div>}
          {away && <div className="note wait"><Icon name="warn" /><span>{plannerAway(away)}<small>{others.length ? T("说的话都会留着，等它连上再处理。急的话，在下面换一个规划者接着做。", "What you say is kept until it is back. In a hurry? Choose another orchestrator below to carry on.") : T("说的话都会留着，等它连上再处理。", "What you say is kept until it is back.")}</small></span></div>}
          {!away && brain?.driver_state === "FAILED" && !brain.stopped && running && <div className="note wait"><Icon name="warn" /><span>{T("规划者这一轮没做完，稍后会自动再试", "The orchestrator's last turn did not finish; it tries again by itself")}<small>{brain.driver_detail}</small></span></div>}
          {(all ? items : items.slice(0, 1)).map((item) => (
            <div className="m ask asks" aria-live="off" key={inboxKey(item)}><b><State is="you" /><span>{["agent_quota", "node_offline", "executor_paused"].includes(item.kind) && `${agentName(desk, item.agent_id)} · `}{headline(item)}</span></b>{(whyMe(item) || itemDetail(item, desk)) && <p>{[whyMe(item), itemDetail(item, desk)].filter(Boolean).join(T("", " "))}</p>}
              <Refused item={item} desk={desk} />
              {item.task_id && outer.reviewing.has(item.task_id) ? <Reviewing /> : <ItemActions item={item.planner_away ? withSendBack(item, desk.projectId) : item} desk={outer} primary={item === primaryItem && !isRefused(item)} />}</div>
          ))}
          {items.length > 1 && <button className="more rest" onClick={() => setAll(!all)}>{all ? T("收起", "Show less") : T(`还有 ${items.length - 1} 件事等你`, `${items.length - 1} more waiting for you`)}<Icon name="down" /></button>}
          {!running && delivered && view && view.run_ids.length > 0 && Date.parse(delivered.at) > Date.parse(feed?.cards.filter((c) => c.run_id).at(-1)?.at ?? "") && <div className="note ok"><Icon name="check" /><span>{delivered.text}</span><time>{clock(delivered.at)}</time></div>}
          {!running && delivery && <div className="m ask"><b><State is="you" /><span>{T("可以交付了", "Ready to deliver")}</span></b>{delivery}</div>}
        </div>
        <div id="comp">
          {below && <button className="down" aria-label={T("到最新", "Jump to the latest")} title={T("到最新", "Jump to the latest")} onClick={() => log.current?.scrollTo({ top: log.current.scrollHeight, behavior: "smooth" })}><Icon name="down" /></button>}
          {settled && <NoPlanner desk={outer} {...nobody} />}
          {!nobody && unchecked && to && <div className="m ask"><b>{T("这个项目没有验收命令", "This project has no check commands")}</b><p>{T(`${agentName(desk, to)} 做完后不会有检查，只有审查。要这样继续吗？验收命令可以在项目的设置里加。`, `Nothing would test what ${agentName(desk, to)} does, it would only be reviewed. Go on like this? Checks are added in the project's settings.`)}</p>
            <div className="acts"><button disabled={busy || onTheWay} onClick={() => submit(true, plan.agrees)}>{plan.agrees ? T("同意，并且不检查", "Agree, and go on without checks") : T("不检查，继续", "Go on without checks")}</button><button className="ghost" onClick={() => choose({ unchecked: false })}>{T("取消", "Cancel")}</button></div></div>}
          {!nobody && to && <Agreement plan={plan} />}
          {about && <p className="agree" role="status"><Icon name="warn" /><span>{about.text}</span></p>}
          <div id="box" className={over ? "over" : ""}>
          <Adding files={files} remove={removeFile} frozen={onTheWay} />
          <textarea ref={input} rows={1} value={draft} onChange={(e) => setDraft(spot, e.target.value)} aria-label={T("说目标或提问", "A goal or a question")}
            placeholder={to ? agentOf(desk, to) === planner ? T(`要 ${plannerName} 自己做什么？`, `What should ${plannerName} do itself?`)
              : T(`要 ${agentName(desk, to)} 做什么？规划者会审查结果`, `What should ${agentName(desk, to)} do? The orchestrator reviews the result`) : running ? T("补充要求，或问进展", "Add a request, or ask how it goes") : T("说一个目标，或者先问问", "Describe a goal, or ask something first")}
            onPaste={(e) => { const found = pasted(e.clipboardData); if (found.length) { e.preventDefault(); add(found); } }}
            onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); submit(); } }} />
          {to && <div className="row"><LevelChoice chip value={level} auto={auto} permission={permission} onPick={(v) => choose({ level: v })} /></div>}
          <div className="row">
            <Select ghost icon={<AgentMark small entity={to ? agentOf(desk, to) : planner} />} value={to ? `a:${to}` : `p:${planner?.brain_id ?? plannerId ?? ""}`} aria-label={T("这句话发给谁", "Who gets this message")}
              onChange={(e) => { const id = e.target.value.slice(2); choose({ unchecked: false, level: null, ...(e.target.value.startsWith("a:") ? { worker: id } : { worker: null, planner: id }) }); }}>
              <option value={`p:${planner?.brain_id ?? plannerId ?? ""}`}>{planner ? plansAs(planner) : T("规划者", "Orchestrator")}</option>
              {others.length > 0 && (current ? <optgroup disabled={held} label={held ? T("换规划者：等这一批做完", "Another orchestrator: once this batch is done") : T("从下一句起换规划者", "Another orchestrator from the next message on")}>{others}</optgroup> : others)}
              {hands.length > 0 && <optgroup label={T("直接交给", "Hand directly to")}>{hands.map((id) => <option key={id} value={`a:${id}`}>{agentName(desk, id)}{offline(id) && T("（离线）", " (offline)")}</option>)}</optgroup>}</Select>
            {PHONE && current ? <span className="to">{autonomyStops().find((x) => x.value === autonomy)?.name}</span> : <Opens className="chip" label={T("自主程度", "Autonomy")} title={autonomyStops().find((x) => x.value === autonomy)?.name} face={<>{autonomyStops().find((x) => x.value === autonomy)?.name}<Icon name="down" /></>}>{() =>
              <Choice label={T("自主程度", "Autonomy")} stops={autonomyStops().filter((x) => !PHONE || x.value !== "full")} value={autonomy} onPick={changeAutonomy} />}</Opens>}
            <span className="gap" />
            <input ref={chooser} type="file" multiple hidden onChange={(e) => { add([...e.target.files ?? []]); e.target.value = ""; }} />
            <button type="button" className="round" onClick={() => chooser.current?.click()} title={T("加图片或文件，也可以直接粘贴", "Add pictures or files; pasting works too")} aria-label={T("加图片或文件", "Add pictures or files")}><Icon name="clip" /></button>
            {running && <button className="ghost batch" disabled={busy} onClick={stop}>{T("停止这一批", "Stop batch")}</button>}
            {/* With something typed it is Send again: a message can be added while the planner answers. */}
            {brain?.turn_here && !draft.trim() && !files.length ? <button key="stop" type="button" className="round send" disabled={busy || ending} onClick={stopAnswer} title={T("让规划者停下，任务继续", "Stop the orchestrator; tasks go on")} aria-label={T("让规划者停下", "Stop the orchestrator")}><i /></button> : <SendButton agrees={Boolean(to && plan.agrees)} why={nobody && (settled ? nobody.text : T("团队还在组建", "The team is still being set up"))} disabled={busy || onTheWay || (!draft.trim() && !files.length) || !allThere(files) || Boolean(about?.stops) || Boolean(to && plan.blocked)} onSend={() => submit(false, Boolean(to && plan.agrees))}
              title={to ? T(`交给 ${agentName(desk, to)}（Enter）`, `Give it to ${agentName(desk, to)} (Enter)`) : T("发送（Enter）", "Send (Enter)")} />}
          </div></div></div></>}
      </div>
      {options && view && <Options view={view} desk={desk} reload={reload} onClose={() => setOptions(false)} />}
    </section>
  );
}
