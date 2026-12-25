// The lines of the canvas to work with: click one to change or cut it, pull one from the handle of a card to another card.
import { Menu as M } from "@base-ui/react/menu";
import { Popover } from "@base-ui/react/popover";
import { useEffect, useRef, useState, type KeyboardEvent, type MouseEvent, type PointerEvent, type ReactNode, type RefObject, type SyntheticEvent } from "react";
import type { Desk } from "./Actions";
import { sure } from "./controls";
import { T } from "./i18n";
import type { Line } from "./Lines";
import { joint, link, nearest, pairOf, pairs, pullPath, relink, stranded, unlink, type Joint } from "./links";
import { CeilingDial } from "./Permission";
import { edgePath, pointOn, type Box } from "./sequence";
import type { Canvas, Edge, Entity } from "./types";
import { Icon, useAct, useSay } from "./ui";
import { editState, entityOf } from "./workspace";

/** A line with its ends in the order they are read in: who acts, then on what. */
interface Tie { edge: Edge; from: Entity; to: Entity }
const nameOf = ({ edge, from, to }: Tie) => `${from.name} ${edge.permission === "peer" ? "↔" : "→"} ${to.name}`;

const MAY_LOOK = () => T("只能查看状态", "May look at its state");
const MAY_RUN = () => T("可以运行命令、传文件", "May run commands and transfer files");

/** What a line means on the server, in one sentence. */
function meaning({ edge, from, to }: Tie, planners: ReadonlySet<string>): string {
  const [a, b] = [from.name, to.name];
  switch (edge.permission) {
    case "delegate": return planners.has(from.id) || (edge.direction !== "directed" && planners.has(to.id)) ? T(`${a} 可以给 ${b} 派任务`, `${a} may give ${b} tasks`)
      : T(`${a} 现在不规划，这条线暂时不起作用`, `${a} does not plan now, so this line has no effect`);
    case "worktree-rw": case "read-write": return T("可以改代码，改动通过检查后才合入", "May change the code; changes are merged once checked");
    case "read-only": return T("只能看代码，不能改", "May read the code, not change it");
    case "exec": return MAY_RUN();
    case "inspect-only": return MAY_LOOK();
    case "hosted-on": return T(`以前留下的线，表示 ${a} 在 ${b} 上${from.kind === "agent" ? "。它能查看那里的状态" : ""}`, `An older line: ${a} is on ${b}${from.kind === "agent" ? " and may look at its state" : ""}`);
    case "peer": return T(`以前留下的线，表示 ${a} 和 ${b} 是同伴。规划者不能靠它派任务`, `An older line: ${a} and ${b} are peers. An orchestrator cannot give tasks along it`);
    case "review-only": return T(`以前留下的线，表示 ${a} 审查 ${b} 的改动。规划者不能靠它派任务`, `An older line: ${a} reviews what ${b} changes. An orchestrator cannot give tasks along it`);
    default: return T("以前留下的线，现在没有作用", "An older line without an effect now");
  }
}

/** What an agent may do on a server or in a container. */
function EnvChoice({ tie: { edge, from, to }, desk }: { tie: Tie; desk: Desk }) {
  const { busy, act } = useAct();
  return <fieldset disabled={busy} aria-label={nameOf({ edge, from, to })}>{([["inspect-only", MAY_LOOK()], ["exec", MAY_RUN()]] as const).map(([value, label]) =>
    <label key={value} className="o"><input type="radio" name={edge.id} checked={edge.permission === value} onChange={() => void act(async () => { await editState((s) => link(s, desk.projectId, from.id, to.id, value)); await desk.refresh(); })} /><span>{label}</span></label>)}</fieldset>;
}

function About({ tie, desk, planners, onCut }: { tie: Tie; desk: Desk; planners: ReadonlySet<string>; onCut: (e: MouseEvent) => void }) {
  const { edge, from, to } = tie;
  const env = to.kind === "env" && ["inspect-only", "exec"].includes(edge.permission);
  const worker = desk.ws.snap.workers.find((w) => w.agent_id === (from.agent_id ?? from.id));
  const code = from.kind === "agent" && to.project_id === desk.projectId && worker?.ceiling; // the dial says what the line allows
  return <section className="edge"><h3>{nameOf(tie)}</h3>
    {env ? <EnvChoice tie={tie} desk={desk} /> : code ? <CeilingDial agent={from} desk={desk} /> : <p className="h">{meaning(tie, planners)}</p>}
    <div className="acts">{to.kind === "project" && planners.has(from.id) ? <p className="h">{T("它在规划。要断开，先在它的设置里让它不再规划。", "It plans. To disconnect it, let it stop planning in its settings first.")}</p>
      : <button type="button" className="ghost out" onClick={onCut}>{T("断开", "Disconnect")}</button>}</div></section>;
}

const WHY = { agents: (a: string, b: string) => T(`只有规划者能派任务，${a} 和 ${b} 都不是`, `Only an orchestrator hands out tasks, and neither ${a} nor ${b} is one`), places: () => T("要连到 Agent 上：这两张卡片之间没有要做的事", "Connect an agent: these two have nothing to do with each other") };
const isNew = (j: Joint): j is Exclude<Joint, string | null> => j !== null && typeof j !== "string";
const stop = (e: SyntheticEvent) => e.stopPropagation(); // the panel lies in the canvas's React tree: a press in it is none on the canvas

/** What `Canvas` hangs in: `layer` beside the cards, `handle` in each of them, `mark` on each while a line is pulled. */
export function useWires({ board, desk, lines, box, view, area, phone, planners, undo }: {
  board: Canvas; desk: Desk; lines: Line[]; box: (id: string) => Box | null; view: { x: number; y: number; k: number }; area: RefObject<HTMLElement | null>;
  phone: boolean; planners: ReadonlySet<string>; undo: RefObject<(() => Promise<void>) | null>;
}): { layer: ReactNode; pulling: boolean; handle: (entity: Entity) => ReactNode; mark: (entity: Entity) => { "data-join"?: string; "data-over"?: boolean } } {
  const { act } = useAct();
  const say = useSay();
  const [open, setOpen] = useState<{ pair: string; t: number } | null>(null);
  const [pull, setPull] = useState<{ from: Entity; x: number; y: number; over: Entity | null } | null>(null);
  const [menu, setMenu] = useState<{ from: Entity; at: HTMLElement } | null>(null);
  const knot = useRef<HTMLElement>(null);
  const pressed = useRef<{ x: number; y: number; id: number; far: boolean } | null>(null);
  const begun = useRef<{ x: number; y: number } | null>(null); // where a press began that may be a click on a line
  const entity = (id: string) => entityOf(desk.ws.state, id);
  const project = desk.projectId;
  const world = (e: { clientX: number; clientY: number }) => { const r = area.current!.getBoundingClientRect(); return { x: (e.clientX - r.left - view.x) / view.k, y: (e.clientY - r.top - view.y) / view.k }; };

  const tie = (edge: Edge): Tie | null => {
    const [a, b] = [entity(edge.source), entity(edge.target)];
    if (!a || !b) return null;
    return a.kind !== "agent" && b.kind === "agent" ? { edge, from: b, to: a } : { edge, from: a, to: b };
  };
  const drawn = phone ? [] : pairs(board.edges).flatMap((edges) => {
    const d = lines.find((l) => l.id === edges[0]!.id)?.d;
    const ties = edges.flatMap((e) => tie(e) ?? []);
    return d && ties.length ? [{ pair: pairOf(edges[0]!.source, edges[0]!.target), d, ties }] : [];
  });

  /** Cuts a line, as the button and the Delete key do. */
  const cut = async (one: Tie, keys: boolean) => {
    const { edge, from, to } = one;
    setOpen(null);
    if (to.kind === "project" && planners.has(from.id)) { say(T(`${from.name} 在规划。先在它的设置里让它不再规划。`, `${from.name} plans. Let it stop planning in its settings first.`), true); return; }
    const n = stranded(edge, from, to, project, (desk.ws.snap.snapshot?.runs ?? []).flatMap((r) => r.tasks)).length;
    if (n && !(await sure({ title: T(`断开 ${from.name} 和 ${to.name}？`, `Disconnect ${from.name} and ${to.name}?`), act: T("断开", "Disconnect"), danger: true,
      text: to.kind === "project" ? T(`${from.name} 还有 ${n} 个没做完的任务，断开后要改派给别人。`, `${from.name} has ${n} unfinished ${n === 1 ? "task, which needs" : "tasks, which need"} another agent then.`)
        : T(`${from.name} 派给它的 ${n} 个任务还没开始，断开后会一直等着，连回来才会做。`, `${n} ${n === 1 ? "task" : "tasks"} from ${from.name} would wait until the two are connected again.`) }))) return;
    await act(async () => {
      await editState((s) => unlink(s, project, edge.id));
      await desk.refresh();
      undo.current = async () => { await editState((s) => relink(s, project, edge)); await desk.refresh(); };
      say(T(`已断开 ${from.name} 和 ${to.name}，按 Ctrl+Z 恢复`, `${from.name} and ${to.name} disconnected; Ctrl+Z connects them again`));
      if (keys) document.querySelector<HTMLElement>(`[data-card="${CSS.escape(from.id)}"]`)?.focus(); // the line that had the focus is gone
    });
  };

  const connect = (a: Entity, b: Entity) => {
    const made = joint(board.edges, a, b, planners);
    if (!made) return;
    if (made === "there") { setOpen({ pair: pairOf(a.id, b.id), t: 0.5 }); return; }
    if (!isNew(made)) { say(WHY[made](a.name, b.name), true); return; }
    const [from, to] = made.from === a.id ? [a, b] : [b, a];
    void act(async () => {
      await editState((s) => link(s, project, made.from, made.to, made.permission));
      await desk.refresh();
      undo.current = async () => { await editState((s) => unlink(s, project, `edge-${made.from}-${made.to}`)); await desk.refresh(); };
      if (to.kind === "env") { setOpen({ pair: pairOf(a.id, b.id), t: 0.5 }); say(T(`已连上 ${from.name} 和 ${to.name}`, `${from.name} and ${to.name} connected`)); }
      else say(T(`已连上 ${from.name} 和 ${to.name}，按 Ctrl+Z 撤销`, `${from.name} and ${to.name} connected; Ctrl+Z undoes it`));
    });
  };

  // Escape while a line is pulled lets go of it, and does nothing else.
  const pulling = pull !== null;
  useEffect(() => {
    if (!pulling) return;
    const key = (e: globalThis.KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault(); e.stopImmediatePropagation();
      if (pressed.current) pressed.current.id = -1;
      setPull(null);
    };
    window.addEventListener("keydown", key, true);
    return () => window.removeEventListener("keydown", key, true);
  }, [pulling]);

  const under = (e: PointerEvent): Entity | null => {
    const id = document.elementFromPoint(e.clientX, e.clientY)?.closest<HTMLElement>("#world>[data-card]")?.dataset.card;
    return (id && entity(id)) || null;
  };
  const down = (e: PointerEvent<HTMLElement>) => {
    if (e.button !== 0) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    pressed.current = { x: e.clientX, y: e.clientY, id: e.pointerId, far: false };
  };
  const move = (from: Entity) => (e: PointerEvent) => {
    const p = pressed.current;
    if (p?.id !== e.pointerId || (!p.far && Math.hypot(e.clientX - p.x, e.clientY - p.y) < 5)) return;
    p.far = true;
    setPull({ from, ...world(e), over: under(e) });
  };
  const up = (from: Entity) => (e: PointerEvent) => {
    const p = pressed.current;
    if (p?.id !== e.pointerId || !p.far) return;
    p.id = -1;
    setPull(null);
    const over = under(e);
    if (over) connect(from, over);
  };

  const others = (from: Entity) => board.cards.flatMap((c) => { const e = entity(c.entity_id); return e && isNew(joint(board.edges, from, e, planners)) ? [e] : []; });
  const handle = (from: Entity) => !phone && <button type="button" className={`pull ${pull?.from.id === from.id || menu?.from.id === from.id ? "on" : ""}`} aria-haspopup="menu" aria-label={T(`把 ${from.name} 连到别的卡片`, `Connect ${from.name} to another card`)}
    title={pull ? undefined : T("拖到另一张卡片上连接", "Drag to another card to connect")} onPointerDown={down} onPointerMove={move(from)} onPointerUp={up(from)} onLostPointerCapture={() => setPull(null)}
    onClick={(e) => { if (e.detail && pressed.current?.far) return; setMenu({ from, at: e.currentTarget }); }}><Icon name="plus" size={12} /></button>;

  const mark = (e: Entity): { "data-join"?: string; "data-over"?: boolean } => {
    if (!pull || e.id === pull.from.id) return {};
    const made = joint(board.edges, pull.from, e, planners);
    return { "data-join": isNew(made) ? "yes" : made === "there" ? "there" : "no", ...(pull.over?.id === e.id ? { "data-over": true } : {}) };
  };

  const show = (pair: string, d: string) => (e: MouseEvent | KeyboardEvent) => setOpen({ pair, t: "clientX" in e ? nearest(d, world(e)) : 0.5 });
  const now = open && drawn.find((x) => x.pair === open.pair);
  const at = now && pointOn(now.d, open.t);
  useEffect(() => { if (open && !now) setOpen(null); }, [open, now]); // it was cut elsewhere meanwhile
  const [mine, theirs] = pull ? [box(pull.from.id), pull.over && ["yes", "there"].includes(mark(pull.over)["data-join"] ?? "") ? box(pull.over.id) : null] : [null, null];

  const layer = <>
    <svg id="hits" style={{ "--k": view.k } as React.CSSProperties}>{drawn.map(({ pair, d, ties }) => <g key={pair}>
      <path className="touch" d={d} data-pair={pair} tabIndex={0} role="button" aria-haspopup="dialog" aria-expanded={open?.pair === pair} aria-label={ties.map((x) => `${nameOf(x)}${T("：", ": ")}${meaning(x, planners)}`).join(T("；", "; "))}
        onPointerDown={(e) => { begun.current = { x: e.clientX, y: e.clientY }; }}
        onClick={(e) => { const b = begun.current; if (!b || Math.hypot(e.clientX - b.x, e.clientY - b.y) < 5) show(pair, d)(e); }}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") { e.preventDefault(); show(pair, d)(e); }
          else if (e.key === "Delete" || e.key === "Backspace") { e.preventDefault(); if (!e.repeat) { if (ties.length === 1) void cut(ties[0]!, true); else show(pair, d)(e); } }
        }} />
      <path className="glow" d={d} /></g>)}</svg>
    {now && at && <><i ref={knot} className="knot" style={{ left: at.x, top: at.y }} />
      <Popover.Root key={now.pair} open onOpenChange={(next, { reason }) => {
        if (next) return;
        setOpen((o) => (o?.pair === now.pair ? null : o));
        if (reason === "escape-key") document.querySelector<SVGElement>(`#hits [data-pair="${CSS.escape(now.pair)}"]`)?.focus(); // Base UI gives the focus back to HTML elements only
      }}>
        <Popover.Portal><Popover.Positioner className="pos" anchor={knot} sideOffset={12} collisionPadding={8}>
          <Popover.Popup className="float" aria-label={now.ties.map(nameOf).join(T("，", ", "))} onPointerDown={stop} onClick={stop} onKeyDown={stop} onFocus={stop} finalFocus={false}>
            {now.ties.map((x) => <About key={x.edge.id} tie={x} desk={desk} planners={planners} onCut={(e) => void cut(x, e.detail === 0)} />)}
          </Popover.Popup></Popover.Positioner></Popover.Portal></Popover.Root></>}
    {menu && <M.Root open onOpenChange={(next) => { if (!next) setMenu(null); }}><M.Portal><M.Positioner className="pos" anchor={menu.at} side="right" align="center" sideOffset={8} collisionPadding={8}>
      <M.Popup className="pop" aria-label={T(`把 ${menu.from.name} 连到`, `Connect ${menu.from.name} to`)} onPointerDown={stop} onClick={stop} onKeyDown={stop} onFocus={stop}>
        {others(menu.from).map((e) => <M.Item key={e.id} className="item" onClick={() => connect(menu.from, e)}><Icon name={e.kind === "project" ? "folder" : e.kind === "env" ? "machine" : "link"} /><span className="grow">{e.name}</span></M.Item>)}
        {!others(menu.from).length && <M.Item className="item" disabled><span className="grow">{T("能连的都连上了", "Everything it can be connected to is connected")}</span></M.Item>}
      </M.Popup></M.Positioner></M.Portal></M.Root>}
    {pull && mine && <svg id="pull" className={theirs ? "fits" : ""} aria-hidden="true"><path d={theirs ? edgePath(mine, theirs) : pullPath(mine, pull)} /><circle cx={pull.x} cy={pull.y} r={4 / view.k} /></svg>}
  </>;
  return { layer, pulling, handle, mark };
}
