// The sidebar: the project, its conversations, and the way to everything that is not on the canvas.
import mark from "../../src/ma_studio/static/brand/brainswat-mark.svg?raw";
import { Fragment, useState, type ReactNode } from "react";
import { agentName, markOf, type Desk } from "./Actions";
import { AgentMark } from "./Agent";
import { api, q } from "./api";
import { childrenOf } from "./Child";
import { Menu, Opens, Tip, type Entry } from "./controls";
import { phase } from "./flow";
import { T, clock, shortClock, lang, setLang } from "./i18n";
import { PHONE } from "./frame";
import { Icon, type IconName } from "./icons";
import { NoticeSwitch, type Notices } from "./Notices";
import { State, type Stand } from "./State";
import { standIcon, stateWords } from "./stages";
import { plainTitle } from "./taskTalk";
import { ThemeChoice } from "./Theme";
import type { Conversation, InboxItem } from "./types";
import { useAct } from "./ui";

export const Logo = () => <span className="logo" role="img" aria-label="BrainSwat" dangerouslySetInnerHTML={{ __html: mark }} />;

/** What a conversation says at a glance: your turn, at work, or nothing. */
export function talkStand(c: Conversation, inbox: InboxItem[]): Stand | null {
  if (inbox.some((i) => i.conversation_id === c.conversation_id || (i.run_id !== null && i.run_id !== undefined && c.run_ids.includes(i.run_id)))) return "you";
  return c.state === "active" ? "run" : null;
}

const SHOWN = 12;
/** The tasks of the conversation that is open: each is a conversation of its own. */
function Children({ view, desk, child, open }: { view: Conversation; desk: Desk; child: string | null; open: (taskId: string) => void }) {
  const [every, setEvery] = useState(false);
  const all = childrenOf(desk.ws.snap.snapshot?.runs ?? [], view);
  const rest = all.length - SHOWN;
  if (!all.length) return null;
  return <div className="kids">
    {rest > 0 && <button type="button" className="nav quiet" onClick={() => setEvery(!every)}><span>{every ? T("收起较早的", "Hide earlier ones") : T(`还有 ${rest} 个较早的`, `${rest} earlier`)}</span></button>}
    {(every ? all : all.slice(-SHOWN)).map((t) => { const now = phase(t, desk.ws.inbox); const word = stateWords(now), is = standIcon(now);
      return <button type="button" key={t.task_id} className={`nav ${t.task_id === child ? "on" : ""}`} onClick={() => open(t.task_id)} title={`${plainTitle(t.title)} · ${agentName(desk, t.target_agent)} · ${word}`}>
        <AgentMark tile {...markOf(desk, t.target_agent)} /><span>{plainTitle(t.title)}</span><State is={is} at={now.step} size={is === "you" ? 14 : 12} word={word} /></button>; })}
  </div>;
}

/** The conversations of this project: open one, name it, put it away. */
export function Conversations({ all, current, pick, desk, reload, child = null, openChild }: {
  all: Conversation[]; current: string | null; pick: (id: string | null) => void; desk: Desk; reload: () => Promise<void>; child?: string | null; openChild?: (taskId: string) => void;
}) {
  const [editing, setEditing] = useState<string | null>(null);
  const [old, setOld] = useState<Conversation[] | null>(null);
  const { busy, act } = useAct();
  const one = (c: Conversation) => `/api/live/conversations/${q(c.conversation_id)}`;
  const readOld = () => api<{ conversations: Conversation[] }>(`/api/live/conversations?project_id=${q(desk.projectId)}&include_archived=true`)
    .then((r) => setOld(r.conversations.filter((c) => c.archived_at && !c.legacy)));
  const putAway = (c: Conversation) => void act(async () => {
    await api(`${one(c)}/${c.archived_at ? "unarchive" : "archive"}`, "POST");
    if (c.conversation_id === current && !c.archived_at) pick(null);
    await reload();
    if (old) await readOld();
  });
  const row = (c: Conversation) => {
    if (editing === c.conversation_id) return <form key={c.conversation_id} className="rename" onSubmit={(e) => { e.preventDefault(); const title = String(new FormData(e.currentTarget).get("title")).trim(); void act(async () => { if (title) { await api(one(c), "PATCH", { title }); await reload(); } setEditing(null); }); }}>
      <input name="title" type="text" autoFocus maxLength={200} defaultValue={c.title ?? ""} aria-label={T("对话名称", "Conversation name")} onBlur={() => setEditing(null)} onKeyDown={(e) => { if (e.key === "Escape") { e.stopPropagation(); setEditing(null); } }} /></form>;
    const is = talkStand(c, desk.ws.inbox), here = c.conversation_id === current;
    const planner = markOf(desk, c.brain_id);
    return <Fragment key={c.conversation_id}><div className="conv">
      <button type="button" className={`nav ${here && !child ? "on" : ""}`} aria-current={here || undefined} onClick={() => pick(c.conversation_id)} title={c.title ?? undefined}>
        {planner.entity ? <AgentMark tile {...planner} /> : <i className="none" />}
        <span>{c.title || T("没有标题", "Untitled")}</span>{is ? <State is={is} at={3} size={14} word={is === "you" ? T("等你", "Waiting for you") : T("进行中", "In progress")} />
          : <>{c.unread > 0 && <i className="new" title={T("有新回复", "New reply")} />}<time title={clock(c.last_activity_at)}>{shortClock(c.last_activity_at)}</time></>}</button>
      <Menu align="end" trigger={<button type="button" className="ghost only more" disabled={busy} aria-label={T("改名或归档", "Rename or archive")}><Icon name="more" /></button>} entries={[
        !c.archived_at && { id: "name", label: T("改名", "Rename"), icon: <Icon name="pen" />, onPick: () => setEditing(c.conversation_id) },
        { id: "away", label: c.archived_at ? T("放回来", "Put back") : T("归档", "Archive"), icon: <Icon name={c.archived_at ? "back" : "archive"} />, onPick: () => putAway(c) }]} /></div>
      {here && openChild && <Children view={c} desk={desk} child={child} open={openChild} />}</Fragment>;
  };
  return <>
    {all.map(row)}
    {!all.length && <p className="h">{T("还没有对话。", "No conversations yet.")}</p>}
    <button type="button" className="nav quiet" onClick={() => (old ? setOld(null) : void act(readOld))}><i className="none" /><span>{old ? T("收起已归档", "Hide archived") : T("已归档的对话", "Archived conversations")}</span></button>
    {old && (old.length ? old.map(row) : <p className="h">{T("没有。", "None.")}</p>)}
  </>;
}

/** What the sidebar and, on a phone, the menu at the top lead to. */
export interface Ways {
  projects: { id: string; name: string; waits: number; /** In another window. */ open: boolean }[]; here: string | null; choose: (id: string) => void; look: () => void;
  /** Opens it in a window of its own. */ apart?: (id: string) => void; openProject: () => void; shelf?: () => void;
  search: () => void; files?: () => void; /** `asks`: suggestions that wait for an answer. */ memory?: { open: () => void; on: boolean; asks: number }; skills?: { open: () => void; on: boolean }; machines: () => void; online: number; connections: () => void; report: () => void;
  /** Only in the Windows application. */ notices?: Notices;
}
export const waitsFor = (n: number): string => T(`${n} 件事等你`, `${n} waiting for you`);
const keys = (key: string) => (/^Mac/.test(navigator.platform) ? `⌘${key}` : `Ctrl ${key}`);
const icon = (name: IconName) => <Icon name={name} />;

export function projectEntries(w: Ways): (Entry | "-" | false)[] {
  const apart = T("在新窗口打开", "Open in a new window");
  return [...w.projects.map((p): Entry => ({ id: p.id, label: p.name, icon: icon("folder"), on: p.id === w.here, onPick: () => w.choose(p.id),
    hint: (p.open || p.waits > 0) && <>{p.open && T("已在另一个窗口打开", "Open in another window")}{p.open && p.waits > 0 && " · "}{p.waits > 0 && <span className="turn">{waitsFor(p.waits)}</span>}</>, end: p.waits > 0 && <State is="you" />,
    more: w.apart && !p.open && p.id !== w.here ? { label: `${apart}${T("：", ": ")}${p.name}`, icon: icon("window"), onPick: () => w.apart!(p.id) } : undefined })), !PHONE && "-",
    !PHONE && { id: "+", label: T("打开项目", "Open a project"), icon: icon("open"), onPick: w.openProject }, w.shelf ? { id: "shelf", label: T("已归档的项目", "Archived projects"), icon: icon("archive"), onPick: w.shelf } : false];
}
export const moreEntries = (w: Ways): (Entry | "-" | false)[] => [
  { id: "lang", label: lang === "zh" ? "English" : "中文", icon: icon("words"), onPick: () => setLang(lang === "zh" ? "en" : "zh") },
  !PHONE && { id: "report", label: T("反馈问题", "Report a problem"), icon: icon("report"), onPick: w.report },
  !PHONE && { id: "classic", label: T("旧版界面", "Classic view"), hint: T("自动化和其余设置", "Automation and other settings"), icon: icon("classic"), onPick: () => { location.href = "/index.html"; } },
];
export const settings = ({ notices }: Ways) => <><div className="appearance"><small>{T("外观", "Appearance")}</small><ThemeChoice /></div>{notices && <div className="appearance"><NoticeSwitch {...notices} /></div>}</>;

/** Beside the name of the project: something waits in another one. */
export const Elsewhere = ({ n }: { n: number }) => { const word = T(`别的项目有 ${n} 件事等你`, `${n} waiting for you in other projects`); return <span className="else" title={word}><State is="you" word={word} /></span>; };

/** `files`: the list of files in the place of the conversations; `popup`: the same beside the folded sidebar. */
export function Side({ ways, name, elsewhere, shut, turning, setShut, fresh, onNew, need, files, popup, children }: {
  ways: Ways; name: string; elsewhere: number; shut: boolean; /** On its way to being folded or not: what is in it fades. */ turning: boolean; setShut: (shut: boolean) => void; fresh: boolean; onNew: () => void; need: { text: string; go: () => void } | null; children: ReactNode;
  files: { tree: () => ReactNode; close: () => void } | null; popup: (() => ReactNode) | null;
}) {
  const item = (face: ReactNode, text: string, pick: (() => void) | undefined, more?: ReactNode, on = false) => {
    const button = <button type="button" className={`nav ${on ? "on" : ""}`} aria-label={text} onClick={pick}>{face}<span>{text}</span>{more}</button>;
    return shut ? <Tip text={text} side="right">{button}</Tip> : button;
  };
  const fold = shut ? T("展开侧栏", "Show the sidebar") : T("收起侧栏", "Fold the sidebar");
  return <nav id="side" className={`${shut ? "shut" : ""} ${turning ? "turning" : ""}`} aria-label={T("主导航", "Main navigation")}>
    <div className="crown"><Menu onOpen={ways.look} trigger={<button type="button" className="nav proj" aria-label={T("换项目", "Change the project")}><Logo /><span>{name}</span>{elsewhere > 0 && <Elsewhere n={elsewhere} />}<Icon name="updown" size={14} /></button>} entries={projectEntries(ways)} />
      <Tip text={`${fold}  Ctrl B`} side="right"><button type="button" className="ghost only" aria-label={fold} onClick={() => setShut(!shut)}><Icon name="side" /></button></Tip></div>
    {item(icon("pen"), T("新对话", "New conversation"), onNew, undefined, fresh)}
    {item(icon("search"), T("搜索", "Search"), ways.search, <kbd>{keys("K")}</kbd>)}
    {need && item(<State is="you" />, need.text, need.go)}
    {files && !shut ? <><h2 className="with">{T("文件", "Files")}<Tip text={T("回到对话", "Back to the conversations")} side="right"><button type="button" className="ghost only" aria-label={T("回到对话", "Back to the conversations")} onClick={files.close}><Icon name="close" size={14} /></button></Tip></h2>
      <div className="talks">{files.tree()}</div></>
      : <><h2>{T("对话", "Conversations")}</h2><div className="talks">{!shut && children}</div></>}
    {shut && popup ? <Opens plain className="nav" side="right" label={T("文件", "Files")} face={icon("folder")}>{popup}</Opens> : ways.files && item(icon("folder"), T("文件", "Files"), ways.files, undefined, files !== null)}
    {ways.memory && item(icon("notes"), T("记忆", "Memory"), ways.memory.open, ways.memory.asks > 0 && <><time>{ways.memory.asks}</time><State is="you" size={14} word={waitsFor(ways.memory.asks)} /></>, ways.memory.on)}
    {ways.skills && item(icon("skills"), T("技能", "Skills"), ways.skills.open, undefined, ways.skills.on)}
    {item(icon("machine"), T("电脑", "Computers"), ways.machines, <time>{T(`${ways.online} 台`, `${ways.online}`)}</time>)}
    {!PHONE && item(icon("link"), T("连接", "Connections"), ways.connections)}
    <Menu trigger={<button type="button" className="nav" aria-label={T("设置", "Settings")}>{icon("gear")}<span>{T("设置", "Settings")}</span></button>} onOpen={ways.notices?.look} entries={moreEntries(ways)} below={settings(ways)} />
  </nav>;
}
