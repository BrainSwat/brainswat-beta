import { Feedback } from "./Feedback";
import { useEvents } from "./Lines";
import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { Reviewing, type Desk } from "./Actions";
import { FileIcon, FileTree, useChanged } from "./FileTree";
import { FileView } from "./FileView";
import { Middle, tooTight, type Face } from "./Middle";
import { Canvas } from "./Canvas";
import { Chat, type ChatMode } from "./Chat";
import { Machines } from "./Machines";
import { Archived } from "./Project";
import { Connections } from "./Connect";
import { useDelivery } from "./Delivery";
import { BATCH, BatchReview, TaskReview } from "./Review";
import { ARRIVED, hasArrived } from "./arrived";
import { Panel } from "./Panel";
import { NewProject, SignIn, TeamSetup } from "./Start";
import { CopiedTeam } from "./CopyTeam";
import { useNotices } from "./Notices";
import { TaskDialog } from "./TaskDialog";
import { OpenFile, type Source } from "./Files";
import { Conversations, Elsewhere, Logo, Side, moreEntries, projectEntries, settings, waitsFor, type Ways } from "./Side";
import { SIGNED_OUT, api, q } from "./api";
import { PHONE, SHELL, useDots } from "./frame";
import { Removed } from "./Phone";
import { onTheComputer } from "./phoneText";
import { nameOf } from "./fileKind";
import { T, lang, watchLang } from "./i18n";
import { storedTheme, watchTheme } from "./Theme";
import { asked, firstProject, likely, openProjects, toWindow, useOpenProjects, useWindow } from "./windows";
import { asksBack } from "./flow";
import { RUNNING, itemsFor, openRuns, plansNow } from "./model";
import { MemoryPage } from "./Memory";
import { SkillsPage } from "./Skills";
import { Search } from "./Search";
import type { Sought } from "./found";
import { CANVAS, DELIVER, MEMORY, SKILLS, close, compare, fileTab, isOpen, isTwo, join, open as put, pin, reviewTab, show, split, tabsOf, type Layout, type Tab } from "./tabs";
import { plainTitle } from "./taskTalk";
import type { Conversation, Team } from "./types";
import { Dialog, Icon, useAct, useSay } from "./ui";
import { keep, useSame } from "./same";
import { whileSeen } from "./sight";
import { Slide } from "./Slide";
import { MIDDLE, SIDE, TALK, pageClass, roomForTwo, useWidth } from "./width";
import { useTabs } from "./useTabs";
import { placeOf } from "./drafts";
import { hasDraft } from "./useDraft";
import { hasFiles } from "./useFiles";
import { canvasOf, comeBack, entityOf, openOn, useWorkspace, type Opened } from "./workspace";
import { Menu, Tip, isCovered } from "./controls";
import { Taken } from "./Taken";
import { State } from "./State";

const narrow = () => window.matchMedia("(max-width: 899px)").matches;
/** Done with: it goes, and the canvas comes back when it was in front. */
const settle = (l: Layout, id: string): Layout => (isOpen(l, id) ? l.on.includes(id) ? show(close(l, id), CANVAS.id) : close(l, id) : l);

/** The way back to a conversation that was folded away. */
function Reopen({ small, waits, open }: { small: boolean; waits: boolean; open: () => void }) {
  const word = waits ? T("展开对话，有事等你", "Show the conversation: something waits for you") : T("展开对话", "Show the conversation");
  return <span id="open"><Tip text={small ? word : `${word}  Ctrl Alt B`}><button type="button" className={small ? "" : "ghost only"} aria-label={word} onClick={open}><Icon name={small ? "chat" : "unfold"} />{small && T("对话", "Chat")}</button></Tip>{waits && <State is="you" size={14} />}</span>;
}

/** Something is typed or added in the box of a new conversation. */
const begun = (projectId: string) => hasDraft(placeOf(projectId, null)) || hasFiles(placeOf(projectId, null));

export function App() {
  useSyncExternalStore(watchLang, () => lang);
  useSyncExternalStore(watchTheme, storedTheme);
  const [wanted, setWanted] = useState<string | null>(asked);
  const [others, lookAround] = useOpenProjects();
  const [projectId, setProjectId] = useState<string | null>(null);
  const { ws, error, linked, refresh, tick } = useWorkspace(projectId, useState(likely)[0]);
  const { act } = useAct();
  const notices = useNotices();
  const say = useSay();
  const [signedOut, setSignedOut] = useState(false);
  const [selected, setSelected] = useState<string | null>(null);
  const [task, setTask] = useState<string | null>(null);
  const [width, setWidth] = useState(window.innerWidth);
  const small = narrow(); // reads the width again at every change of it
  const [mode, setMode] = useState<ChatMode>(() => (sessionStorage.getItem("bswat-chat") as ChatMode | null) ?? "side"); // a reload keeps the view
  useEffect(() => sessionStorage.setItem("bswat-chat", mode), [mode]);
  const [over, setOver] = useState<boolean | null>(null); // while its edge is pulled: whether it covers the canvas; the mode changes when the hand lets go
  // In a small window the sidebar starts folded; whoever folds or opens it is remembered.
  const [away, setAway] = useState(() => (sessionStorage.getItem("bswat-side") ?? localStorage.getItem("bswat-side") ?? (window.innerWidth < 1200 ? "shut" : "open")) === "shut");
  const [sideW, setSideW] = useWidth("side", SIDE, 224);
  const [talkW, setTalkW] = useWidth("talk", TALK, width < 1280 ? 360 : 392); // the right column: the conversation, or the settings of a card in its place
  const stage = useRef<HTMLElement>(null);
  const [insists, setInsists] = useState(false); // opened it again although two tabs beside each other need its room
  const [files, setFiles] = useState(false); // in the place of the conversations in the sidebar
  // What is open in the middle. With no room for two beside each other they stand in one row until there is.
  const [layout, setTabs] = useTabs(projectId);
  const column = mode !== "off" || selected !== null ? talkW : 0;
  const makesWay = !insists && (width < 1500 || !roomForTwo(width, sideW, column));
  const side = useDots() ? { ...SIDE, rail: 88 } : SIDE;
  const tight = small || !roomForTwo(width, away || makesWay ? side.rail : sideW, column);
  const seen = tight ? join(layout) : layout, two = isTwo(seen);
  const shut = away || (two && makesWay);
  const apart = isTwo(layout);
  useEffect(() => { if (!apart) setInsists(false); }, [apart]);
  const setShut = (next: boolean) => { for (const store of [sessionStorage, localStorage]) store.setItem("bswat-side", next ? "shut" : "open"); setAway(next); setInsists(!next && apart); };
  const fronts = seen.groups.map((g, i) => g.find((t) => t.id === seen.on[i])!);
  const canvasSeen = fronts.some((t) => t.kind === "canvas");
  const [mention, setMention] = useState<{ path: string } | null>(null); // for the box to write in
  const [opening, setOpening] = useState(false);
  useEffect(() => { // a folder from the desktop: the form takes it from there
    const look = () => { if (hasArrived()) setOpening(true); };
    look();
    window.addEventListener(ARRIVED, look);
    return () => window.removeEventListener(ARRIVED, look);
  }, []);
  const [machines, setMachines] = useState(false);
  const [searching, setSearching] = useState(false);
  const [sought, setSought] = useState<Sought | null>(null);
  const [feedback, setFeedback] = useState(false);
  const [shelf, setShelf] = useState(false);
  const [links, setLinks] = useState<"all" | "tailscale" | null>(null);
  const [fresh, setFresh] = useState<string | null>(null); // a project opened just now: its team is set up unasked
  const [copied, setCopied] = useState<Team | null>(null); // what came along from another project's team
  const [tall, setTall] = useState(240);
  // Both belong to a project: what was read about the one left a moment ago is not this one's, and neither is the
  // conversation that was open there. What is typed here must never go to another project's conversation.
  const [heard, setHeard] = useState<{ projectId: string; all: Conversation[] } | null>(null);
  const [opened, setOpened] = useState<Opened>(() => JSON.parse(sessionStorage.getItem("bswat-opened") ?? "{}") as Opened); // a reload keeps it
  const conversations = heard && heard.projectId === projectId ? heard.all : null;
  const current = (projectId && opened[projectId]) || null;
  /** With `from`, only while that one is still open there: a late answer takes nobody away from where they went meanwhile. */
  const setCurrent = useCallback((id: string | null, from?: string | null) => {
    if (projectId) setOpened((now) => (from !== undefined && (now[projectId] ?? null) !== from ? now : { ...now, [projectId]: id }));
  }, [projectId]);
  // The task of a conversation that is open as a conversation of its own.
  const [inside, setInside] = useState<{ conversation: string; task: string } | null>(null);
  const child = inside && inside.conversation === current ? inside.task : null;
  const openChild = (task: string | null) => setInside(task && current ? { conversation: current, task } : null);

  const projects = useMemo(() => (ws?.snap.projects ?? []).filter((p) => !p.archived_at), [ws?.snap.projects]);
  useEffect(() => {
    if (!ws || !others || (projectId && projects.some((p) => p.project_id === projectId))) return;
    const pick = firstProject(projects.map((p) => p.project_id), wanted, others);
    if (pick) setProjectId(pick);
  }, [ws, projects, projectId, wanted, others]);
  const mine = useWindow(projectId, projects.find((p) => p.project_id === projectId)?.name);

  useEffect(() => {
    const out = () => setSignedOut(true);
    const size = () => setWidth(window.innerWidth);
    window.addEventListener(SIGNED_OUT, out);
    window.addEventListener("resize", size);
    return () => { window.removeEventListener(SIGNED_OUT, out); window.removeEventListener("resize", size); };
  }, []);

  const board = ws && projectId ? canvasOf(ws.state, projectId) : null;
  const entities = useMemo(() => (ws && board ? board.cards.flatMap((c) => entityOf(ws.state, c.entity_id) ?? []) : []), [ws?.state, board]);
  const planners = entities.filter((e) => plansNow(e, ws?.brains ?? []));
  const planner = planners[0];
  const project = projects.find((p) => p.project_id === projectId);
  // Its team was set up once: whoever is taken off later stays off, and the page says what is missing.
  const upAndRunning = Boolean(project && board && planner);
  useEffect(() => { if (upAndRunning) setFresh((id) => (id === projectId ? null : id)); }, [upAndRunning, projectId]);

  const here = useRef<string | null>(null);
  const reload = useCallback(async () => {
    if (!projectId || here.current !== projectId) return; // begun in the project before
    const { conversations: all } = await api<{ conversations: Conversation[] }>(`/api/live/conversations?project_id=${q(projectId)}`);
    if (here.current === projectId) setHeard((old) => keep(old, { projectId, all })); // an answer about the project left meanwhile is dropped
  }, [projectId]);
  useEffect(() => { here.current = projectId; setSelected(null); setTask(null); if (projectId) setOpened((now) => comeBack(now, projectId, begun(projectId))); }, [projectId]);
  useEffect(() => { void reload().catch(() => undefined); }, [reload, tick]);
  useEffect(() => { if (projectId && conversations) setOpened((now) => openOn(now, projectId, conversations, begun(projectId))); }, [projectId, conversations]);

  useEffect(() => sessionStorage.setItem("bswat-opened", JSON.stringify(opened)), [opened]);
  // The page shows one project; what waits in another must not go unseen.
  const [totals, setTotals] = useState<Record<string, number>>({});
  const many = projects.length > 1;
  useEffect(() => {
    if (!many || !projectId) return;
    const read = () => { lookAround(); void api<{ projects: Record<string, number> }>("/api/live/inbox-totals").then((now) => setTotals(now.projects), () => undefined); };
    read();
    return whileSeen(read, 10_000);
  }, [many, projectId]);
  const elsewhere = projects.reduce((n, p) => n + (p.project_id === projectId ? 0 : totals[p.project_id] ?? 0), 0);

  const runs = ws?.snap.snapshot?.runs ?? [];
  const open = openRuns(runs);
  const events = useEvents(projectId, ws?.snap.project_id === projectId ? ws?.snap.snapshot?.runs : undefined, ws?.inbox ?? [], tick);
  // A step at work is shown by one light: in the conversation where it covers the canvas or lies over its lower half, else on the canvas.
  const inTalk = mode === "full" || (small && mode === "side") || !canvasSeen;
  /** The middle comes into sight: from under the conversation, on a phone also from under a card's settings. */
  const uncover = () => { setMode((m) => (m === "full" ? "side" : m)); if (small) setSelected(null); };
  const openFile = useSame((source: Source, keep = false) => { uncover(); if (small) setFiles(false); setTabs((l) => put(l, fileTab(source, keep ? {} : { temp: true }))); });
  const delivers = isOpen(layout, DELIVER.id);
  const delivery = useDelivery(projectId, project?.integration_commit ?? null, Boolean(ws) && open.length === 0, refresh, {
    open: delivers, show: () => { setSelected(null); uncover(); setTabs((l) => put(l, DELIVER)); }, close: () => setTabs((l) => settle(l, DELIVER.id)) }, project);

  const nothingToSend = delivers && !delivery.hand; // sent, or new work began
  useEffect(() => { if (nothingToSend) setTabs((l) => settle(l, DELIVER.id)); }, [nothingToSend, setTabs]);
  useEffect(() => () => setTabs((l) => close(l, DELIVER.id)), [setTabs]); // the project was left
  const commit = project?.integration_commit ?? null;
  const changed = useChanged(projectId, commit, files || tabsOf(layout).some((t) => t.kind === "file" && !t.source.taskId));
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (isCovered()) return;
      const ctrl = (e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey;
      if (ctrl && e.key === "k" && projectId) { e.preventDefault(); setSearching(true); }
      if (ctrl && e.key === "b") { e.preventDefault(); setShut(!shut); }
      if (e.ctrlKey && e.altKey && !e.shiftKey && e.code === "KeyB") { e.preventDefault(); setSelected(null); setMode((now) => (now === "off" ? "side" : "off")); }
      if (ctrl && e.key === "e") { e.preventDefault(); setSelected(null); setMode((now) => (now === "full" ? "side" : "full")); }
      if (ctrl && e.key === "\\" && mode !== "full" && tabsOf(layout).length > 1) { e.preventDefault(); if (tight) say(tooTight()); else setTabs(split); }
      if (e.key === "Escape" && !(e.target as HTMLElement).closest?.("form.inline")) { if (selected) setSelected(null); else if (mode === "full") setMode("side"); else setTabs((l) => show(l, CANVAS.id)); }
    };
    window.addEventListener("keydown", key, true); // before what lies above the page closes on the same key
    return () => window.removeEventListener("keydown", key, true);
  }, [selected, mode, shut, tight, layout, setTabs, projectId]);

  const report = feedback && <Feedback ws={ws} onClose={() => setFeedback(false)} />;
  const signIn = signedOut && <SignIn onDone={() => { setSignedOut(false); void refresh(); }} />;
  if (PHONE && signedOut) return <div id="app" className="bareapp"><Removed /></div>;
  if (!ws) return <div id="app" className="bareapp"><main className="bare">{error ? <div className="start"><b>{T("连不上 BrainSwat", "BrainSwat does not answer")}</b><p className="h">{error}</p>{!PHONE && <div className="acts"><button onClick={() => setFeedback(true)}>{T("反馈问题", "Report a problem")}</button></div>}</div> : null}</main>{signIn}{report}</div>;

  const inbox = ws.inbox;
  const lost = !linked || error !== null; // what is on screen may be old: no "all quiet" beside it
  const working = new Set(open.flatMap((r) => r.tasks).filter((t) => RUNNING.includes(t.status)).map((t) => t.target_agent)).size;
  const first = inbox[0] ?? null;
  // What on screen asks for a decision: one of them has the orange button, the one used last where there are two.
  const asks = inbox.filter((i) => i.kind === "memory_suggestion").length;
  const settles = (t: Tab) => t.kind === "deliver" || (t.kind === "memory" && asks > 0) || (t.kind === "review" && inbox.some((i) => i.task_id === t.task));
  const front = fronts[seen.focus]!;
  const lead = settles(front) ? front : fronts.find(settles);
  const openSkills = () => { setSelected(null); uncover(); setTabs((l) => put(l, SKILLS)); };
  const openMemory = () => { setSelected(null); uncover(); setTabs((l) => put(l, MEMORY)); };
  const desk: Desk | null = projectId ? {
    ws, projectId, entities, refresh, unsent: Boolean(delivery.waiting), openTask: setTask, reviewing: new Set(fronts.flatMap((t) => (t.kind === "review" ? [t.task] : t.kind === "deliver" ? [BATCH] : []))),
    seeChanges: (id) => { setTask(null); setSelected(null); uncover(); setTabs((l) => put(l, reviewTab(id))); }, settled: (id) => setTabs((l) => settle(l, reviewTab(id).id)),
    browse: () => { setFiles(true); if (small) setSelected(null); else if (shut) setShut(false); }, openMachines: () => setMachines(true), openTailscale: () => setLinks("tailscale"),
    openChat: (id) => { if (id) setCurrent(id); if (small) setTabs((l) => show(l, CANVAS.id)); setMode((m) => (m === "off" ? "side" : m)); }, openMemory,
  } : null;
  const asking = open.find((run) => asksBack(run, ws.brains));
  const showNeed = () => {
    const talk = !first && asking && conversations?.find((c) => c.run_ids.includes(asking.run_id));
    if (talk) { if (small) setTabs((l) => show(l, CANVAS.id)); setCurrent(talk.conversation_id); setMode((m) => (m === "off" ? "side" : m)); }
    if (first?.kind === "tailnet_request") { setLinks("tailscale"); return; } // it belongs to no card and to no conversation
    if (!first) return;
    if (mode === "full") setMode("side");
    setTabs((l) => show(l, CANVAS.id));
    const holder = entities.find((e) => itemsFor(e, [first], runs.flatMap((r) => r.tasks)).length);
    if (holder) setSelected(holder.id); else setMode("side");
  };
  const made = async (id: string) => { setFresh(id); setWanted(id); await refresh(); setProjectId(id); setOpening(false); };
  const leap = (id: string) => void toWindow(id, () => say(T("没能打开新窗口。浏览器可能拦住了它，请允许这个页面弹出窗口。", "The new window did not open. The browser may have stopped it: allow this page to open windows.")));
  /** In this window, or over to the one that has it. */
  const choose = (id: string) => void openProjects().then((open) => { if (id === projectId) return; if (open.has(id)) leap(id); else { setWanted(id); setProjectId(id); } });
  const newProject = <NewProject nodes={ws.nodes} dialog={ws.snap.folder_dialog === true} taken={ws.snap.project_index.map((p) => p.project_id)} onMade={made} />;
  const archived = ws.snap.project_index.filter((p) => p.archived_at);
  const team = projectId && project && (!board || !planner);
  const teams = projects.filter((p) => p.project_id !== projectId && ws.state.canvases.some((c) => c.id === ws.state.project_canvas?.[p.project_id] && c.cards.some((x) => x.kind === "agent")));
  const entity = entities.find((e) => e.id === selected) ?? null;

  const talks = (conversations ?? []).filter((c) => !c.legacy);
  const need = inbox.length ? { text: waitsFor(inbox.length), go: showNeed } : asking && !working ? { text: T("规划者在等你回话", "The orchestrator waits for your answer"), go: showNeed } : null;
  const ways: Ways = {
    projects: projects.map((p) => ({ id: p.project_id, name: p.name, waits: p.project_id === projectId ? 0 : totals[p.project_id] ?? 0, open: p.project_id !== projectId && (others?.has(p.project_id) ?? false) })), here: projectId, choose, look: lookAround, apart: small || PHONE ? undefined : leap, openProject: () => setOpening(true), shelf: archived.length && !PHONE ? () => setShelf(true) : undefined,
    search: () => setSearching(true), files: desk && board ? () => setFiles((now) => !now) : undefined, memory: desk && board && !PHONE ? { open: openMemory, on: front.kind === "memory", asks } : undefined, skills: desk && board && !PHONE ? { open: openSkills, on: front.kind === "skills" } : undefined, machines: () => setMachines(true), online: ws.nodes.filter((n) => n.node_status === "ONLINE").length, connections: () => setLinks("all"), report: () => setFeedback(true), notices,
  };
  const talkTo = (id: string | null) => { if (!id || small) setTabs((l) => show(l, CANVAS.id)); /* on a phone any other tab lies over the conversation */ setInside(null); setCurrent(id); setSelected(null); setMode((m) => (m === "off" ? "side" : m)); };
  /** To a conversation that may be in another project. */
  const goTo = ({ project_id: id, conversation_id: talk }: { project_id: string; conversation_id: string }) => {
    if (id === projectId) return talkTo(talk);
    if (!projects.some((p) => p.project_id === id)) return say(T("那个项目已经归档了，先把它放回来", "That project is archived. Put it back first"));
    setOpened((now) => ({ ...now, [id]: talk }));
    setMode((m) => (m === "off" ? "side" : m));
    choose(id);
  };
  const begin = Boolean(board && planner && !current && !small && mode === "side" && canvasSeen && !two); // nothing is open: the box to write in stands in the middle
  // The conversation, or a card's settings, takes the right side of the window; under a conversation that covers all, nothing moves.
  const right = !small && (selected || (mode !== "off" && !begin)) ? talkW : 0;
  const titleOf = (id: string) => plainTitle(runs.flatMap((r) => r.tasks).find((t) => t.task_id === id)?.title ?? "");
  const faceOf = (t: Tab): Face => {
    if (t.kind === "canvas") return { name: T("画布", "Canvas"), icon: <Icon name="canvas" size={14} /> };
    if (t.kind === "deliver") return { name: delivery.hand?.title ?? T("交付", "Deliver"), icon: <Icon name="diff" size={14} /> };
    if (t.kind === "memory") return { name: T("记忆", "Memory"), icon: <Icon name="notes" size={14} /> };
    if (t.kind === "skills") return { name: T("技能", "Skills"), icon: <Icon name="skills" size={14} /> };
    if (t.kind === "review") { const title = titleOf(t.task); return { name: title ? T(`改动：${title}`, `Changes: ${title}`) : T("改动", "Changes"), icon: <Icon name="diff" size={14} />, title }; }
    const title = t.source.taskId && titleOf(t.source.taskId);
    return { name: nameOf(t.source.path), icon: <FileIcon path={t.source.path} />, note: t.was && T("改动前", "before"), title: [t.source.path, title && T(`「${title}」交回的那一版`, `as handed in by “${title}”`)].filter(Boolean).join("\n") };
  };
  const acts = {
    compare: (source: Source) => { if (tight) say(tooTight()); setTabs((l) => compare(l, source)); },
    ask: (path: string) => { setInside(null); setSelected(null); setMode((m) => (m === "off" ? "side" : m)); if (small) setTabs((l) => show(l, CANVAS.id)); setMention({ path }); },
  };
  const tree = desk && ((onOpen: (source: Source, keep: boolean) => void) => <FileTree projectId={desk.projectId} stamp={commit ?? ""} on={front.kind === "file" ? front.source : null} changed={changed} onOpen={onOpen} />);
  const word = lost ? T("连接断开，正在重连", "Connection lost, reconnecting") : null;
  const quits = ws.snap.winding_down && !lost && <div className="banner"><State is="wait" /><span>{T("做完手头的就退出，不再开始新任务", "Quits when the running work is done; nothing new starts")}</span>
    {!PHONE && <button type="button" className="link" onClick={() => void act(async () => { await api("/api/live/app/winding-down", "POST", { on: false }); await refresh(); })}>{T("不退出了", "Keep running")}</button>}</div>;

  return (<OpenFile.Provider value={openFile}>
    <div id="app" className={pageClass(shut, small, Boolean(project))}>
      {project && (small ? <header>
        <Menu onOpen={lookAround} trigger={<button type="button" className="nav proj"><Logo /><span>{project.name}</span>{elsewhere > 0 && <Elsewhere n={elsewhere} />}<Icon name="updown" size={14} /></button>} entries={projectEntries(ways)} />
        {need && <button type="button" className="needs" onClick={need.go}><State is="you" /><span>{need.text}</span></button>}
        <Menu align="end" trigger={<button type="button" className="ghost only" aria-label={T("更多", "More")}><Icon name="more" /></button>} onOpen={ways.notices?.look} below={settings(ways)} entries={[
          { id: "search", label: T("搜索", "Search"), icon: <Icon name="search" />, onPick: ways.search }, ways.files ? { id: "files", label: T("文件", "Files"), icon: <Icon name="file" />, onPick: ways.files } : false, ways.memory ? { id: "memory", label: T("记忆", "Memory"), icon: <Icon name="notes" />, end: asks > 0 && <State is="you" word={waitsFor(asks)} />, onPick: ways.memory.open } : false, ways.skills ? { id: "skills", label: T("技能", "Skills"), icon: <Icon name="skills" />, onPick: ways.skills.open } : false, { id: "machines", label: T("电脑", "Computers"), icon: <Icon name="machine" />, onPick: ways.machines },
          !PHONE && { id: "links", label: T("连接", "Connections"), icon: <Icon name="link" />, onPick: ways.connections }, "-", ...moreEntries(ways)]} />
      </header> : null)}
      <Slide name="side" edge="left" limits={side} width={sideW} open={!shut} label={T("侧栏的宽度", "Width of the sidebar")} restMin={MIDDLE + TALK.min + 8} onReset={() => { setSideW(null); setShut(false); }}
        onEnd={(open, px) => { if (px) setSideW(px); if (open === shut) setShut(!open); }} column={project !== undefined && !small && ((folded, turning) =>
          <Side ways={ways} name={project.name} elsewhere={elsewhere} shut={folded} turning={turning} setShut={setShut} files={files && board && tree ? { tree: () => tree(openFile), close: () => setFiles(false) } : null} popup={board && tree && (() => tree(openFile))} fresh={!current} onNew={() => talkTo(null)} need={need}>
        {desk && <Conversations all={talks} current={current} pick={talkTo} desk={desk} reload={reload} child={child} openChild={(id) => { openChild(id); setSelected(null); setMode((m) => (m === "off" ? "side" : m)); }} />}</Side>)}>
      <main ref={stage} className={`${board ? "" : "bare"} ${tabsOf(seen).length > 1 ? "rowed" : ""} ${canvasSeen ? "" : "over"}`} style={{ "--right": `${right}px`, "--talk": `${talkW}px` } as React.CSSProperties}>
        {(word || quits) && <div className="banners">{word && <div className="banner" role="status"><State is="bad" /><span>{word}</span></div>}{quits}</div>}
        {board && desk && <>
          <Slide name="talk" edge="right" limits={TALK} width={talkW} open={right > 0} still={small || begin || mode === "full"} label={T("对话的宽度", "Width of the conversation")} restMin={MIDDLE} frame={stage} column={() => null} cover={small || begin || selected ? undefined : { on: mode === "full", tell: setOver }}
            onReset={() => { setTalkW(null); if (!selected) setMode("side"); }} onEnd={(open, px) => { if (px) setTalkW(px); if (open === "over") setMode("full"); else if (!open) { setSelected(null); setMode("off"); } else if (!selected) setMode("side"); }}>
          <Middle key={projectId} layout={layout} seen={seen} set={setTabs} tight={tight} face={faceOf} inert={mode === "full"} waits={inbox.length || delivery.waiting ? "you" : open.length ? "run" : null}
            stays={(id) => id === DELIVER.id && Boolean(delivery.hand?.going)}>{(t) => t.kind === "canvas"
              ? <Canvas board={board} desk={desk} selected={selected} onSelect={setSelected} phone={small} hidden={mode === "full" || !canvasSeen} events={events} lights={!inTalk}
                covered={{ bottom: small && mode === "side" ? window.innerHeight * 0.5 : small ? 0 : 44, top: begin ? tall + 40 : SHELL && !small && tabsOf(seen).length < 2 ? 24 : 0 }} several={delivery.several} delivery={delivery.button(false)} deliver={delivery.waiting} plain={begin} />
              : t.kind === "review" ? <TaskReview taskId={t.task} desk={desk} tick={tick} lead={lead === t} onGone={() => setTabs((l) => close(l, t.id))} onDetails={() => setTask(t.task)} />
                : t.kind === "memory" ? <MemoryPage here={project?.name ?? ""} desk={desk} lead={lead === t} openTalk={goTo} />
                : t.kind === "skills" ? <SkillsPage desk={desk} dialog={ws.snap.folder_dialog === true} />
                : t.kind === "deliver" ? delivery.hand && <BatchReview hand={delivery.hand} desk={desk} lead={lead === t} />
                  : <FileView source={t.source} was={t.was} diff={t.source.taskId ? undefined : changed.get(t.source.path)} stamp={t.source.taskId ? "" : commit ?? ""} from={(t.source.taskId && titleOf(t.source.taskId)) || undefined} acts={{ ...acts, open: (to) => { setTabs((l) => pin(l, t.id)); openFile(to); } }} />}</Middle></Slide>
          {mode === "off" && !selected && <Reopen small={small} waits={inbox.length > 0 || Boolean(delivery.waiting)} open={() => setMode("side")} />}
          <Chat desk={desk} tick={tick} events={events} lit={inTalk} mode={over === null ? mode : over ? "full" : "side"} setMode={setMode} planners={planners} canvasId={board.id} start={begin} small={small} child={child} openChild={openChild}
            sought={sought} onSought={() => setSought(null)} conversations={talks} current={current} setCurrent={setCurrent} reload={reload}
            mention={mention} onMentioned={() => setMention(null)} primaryItem={lead ? null : first} delivery={delivery.waiting && !begin ? desk.reviewing.has(BATCH) ? <Reviewing /> : delivery.button(!first && !lead) : null} delivered={delivery.delivered} settling={fresh === projectId} onTall={setTall} />
          <Panel entity={entity} desk={desk} onClose={() => setSelected(null)} delivery={delivery.button(false)} />
        </>}
        {team && PHONE && <div className="start"><b>{T("这个项目的 Agent 还没有设置好", "The agents of this project are not set up yet")}</b><p className="h">{onTheComputer()}</p></div>}
        {team && !PHONE && <TeamSetup key={projectId} projectId={projectId} over={board !== null} auto={fresh === projectId} nodes={ws.nodes} refresh={refresh} teams={teams} onCopied={setCopied} onReady={refresh} />}
        {!projects.length && <><div className="welcome"><Logo /><h1>{T("打开一个项目", "Open a project")}</h1><p>{T("几个 Agent 一起改它的代码，每一步都看得见，你点头才交付。", "Several agents work on its code together. You see every step, and nothing is delivered without you.")}</p></div>{PHONE ? <p className="h">{onTheComputer()}</p> : <>{newProject}<button className="more shelf" onClick={() => setLinks("tailscale")}>{T("只让这台电脑帮别的电脑干活", "Only have this computer work for another one")}</button>{archived.length > 0 && <button className="more shelf" onClick={() => setShelf(true)}>{T("已归档的项目", "Archived projects")}</button>}</>}</>}
      </main></Slide>
      {files && small && board && tree && <Dialog title={T("文件", "Files")} onClose={() => setFiles(false)}>{tree(openFile)}</Dialog>}
      {searching && project && <Search projectId={project.project_id} name={project.name} onClose={() => setSearching(false)} onTalk={talkTo} onSaid={(one) => { setSought(one); talkTo(one.hit.conversation_id); }} onFile={(path) => openFile({ projectId: project.project_id, ref: "integration", path })} />}
      {opening && projects.length > 0 && <Dialog title={T("打开项目", "Open a project")} onClose={() => setOpening(false)}>{newProject}</Dialog>}
      {machines && <Machines nodes={ws.nodes} snap={ws.snap} refresh={refresh} tick={tick} onTailscale={() => { setMachines(false); setLinks("tailscale"); }} onClose={() => setMachines(false)} />}
      {shelf && <Archived projects={archived} refresh={refresh} onClose={() => setShelf(false)} onBack={(id) => { setShelf(false); choose(id); }} />}
      {copied && <CopiedTeam team={copied} from={ws.snap.project_index.find((p) => p.project_id === copied.copied?.from_project_id)?.name ?? ""} onClose={() => setCopied(null)} />}
      {links && <Connections at={links === "tailscale" ? links : undefined} tick={tick} nodes={ws.nodes} onMachines={() => { setLinks(null); setMachines(true); }} onClose={() => setLinks(null)} />}
      {task && desk && <TaskDialog key={task} taskId={task} desk={desk} tick={tick} onClose={() => setTask(null)} />}
      {delivery.dialog}
      <p className="aloud" role="status" aria-live="polite">{events.said}</p>
      {mine.taken && project && <Taken name={project.name} ways={ways} take={mine.take} />}
      {signIn}
      {report}
    </div></OpenFile.Provider>
  );
}
