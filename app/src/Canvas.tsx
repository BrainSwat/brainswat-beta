import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type PointerEvent as Pointer } from "react";
import { agentName, type Desk } from "./Actions";
import { AgentMark, QuotaRing, productOf } from "./Agent";
import { BIN_AFTER, BIN_TAKES, Bin, binBox, binWatch, middleOf, type Held } from "./Bin";
import { Knobs } from "./Knobs";
import { AgentBody, ProjectBody } from "./Cards";
import { envWhere } from "./env";
import { envLine, otherLine, plannerLine, projectLine, type LineState } from "./flow";
import { PHONE } from "./frame";
import { T } from "./i18n";
import { Lines, type Line, type useEvents } from "./Lines";
import { useWires } from "./Link";
import { RUNNING, envCard, itemsFor, plansNow, shortCount, tokensUsed } from "./model";
import { TaskOrder } from "./Order";
import { edgePath, freeSpot, orderOf, spread, type Box } from "./sequence";
import type { Canvas as Board, Entity } from "./types";
import { Icon, useAct, useSay } from "./ui";
import { AddToCanvas, takeOff } from "./Team";
import { entityOf, saveCards } from "./workspace";
import { isCovered } from "./controls";

const W = 264;
const PHONE_W = W + 290;
interface View { x: number; y: number; k: number }
/** Seen from further away the cards say less, in larger type. */
const farOf = (k: number) => (k < 0.66 ? 2 : k < 0.92 ? 1 : 0);

export function Canvas({ board, desk, selected, onSelect, covered, hidden, several, delivery, deliver, plain, phone, events, lights }: {
  board: Board; desk: Desk; selected: string | null; onSelect: (id: string | null) => void;
  covered: { bottom: number; top: number }; hidden: boolean; several: boolean; delivery: React.ReactNode; deliver: boolean; plain: boolean; phone: boolean;
  events: ReturnType<typeof useEvents>; lights: boolean; // whether the lights of the steps run here
}) {
  const { ws, projectId } = desk;
  const area = useRef<HTMLDivElement>(null);
  const world = useRef<HTMLDivElement>(null);
  const [view, setView] = useState<View>({ x: 0, y: 0, k: 1 });
  const [adding, setAdding] = useState(false);
  const { act } = useAct();
  const say = useSay();
  const undo = useRef<(() => Promise<void>) | null>(null);
  useEffect(() => { undo.current = null; }, [desk.projectId]);
  /** Take a card off the canvas; says whether it is gone. It stays when the operator thinks better of it, and `act` says why when it must. */
  const remove = async (entity: Entity): Promise<boolean> => {
    let gone = false;
    await act(async () => {
      const back = await takeOff(entity, desk);
      if (!back) return;
      gone = true;
      undo.current = back;
      onSelect(null);
      say(T(`已拿掉 ${entity.name}，按 Ctrl+Z 恢复`, `${entity.name} taken off; Ctrl+Z brings it back`));
    });
    return gone;
  };
  // Delete takes the selected card off, Ctrl+Z puts the last one back. Never while typing, in a dialog or unseen under the conversation.
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      const at = e.target as HTMLElement;
      if (hidden || e.defaultPrevented || e.repeat || isCovered() || at.closest("input, textarea, select, [contenteditable]")) return;
      const entity = desk.entities.find((x) => x.id === selected);
      if ((e.key === "Delete" || e.key === "Backspace") && entity && !PHONE && !at.closest("#order")) {
        e.preventDefault();
        void remove(entity);
      } else if ((e.ctrlKey || e.metaKey) && !e.shiftKey && e.key.toLowerCase() === "z" && undo.current) {
        e.preventDefault();
        const back = undo.current;
        undo.current = null;
        void act(async () => { await back(); say(T("已恢复", "Undone")); });
      }
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  });
  const [glide, setGlide] = useState(false);
  const ease = () => { setGlide(true); setTimeout(() => setGlide(false), 400); };
  const own = useRef(false); // the operator moved the view
  const lent = useRef<{ base: number; by: number } | null>(null); // where it was, and how far an open card's settings pushed it
  const mine = () => { own.current = true; lent.current = null; };
  const [moved, setMoved] = useState<Record<string, { x: number; y: number }>>({});
  const [held, setHeld] = useState<Held | null>(null); // the card on its way to the bin
  const [heights, setHeights] = useState<Record<string, number>>({});
  const planners = new Set(board.cards.map((c) => entityOf(ws.state, c.entity_id)).filter((e) => e && plansNow(e, ws.brains)).map((e) => e!.id));
  // A phone shows the cards in two columns, big enough to read; where they stand on the canvas stays as it is.
  const rank = (e: Entity) => (planners.has(e.id) ? 0 : e.kind === "project" ? 1 : 2);
  // At rest the cards are low, so their rows stand closer; where they are saved stays as it is. They close up towards one
  // height that stays the same while the canvas is shown: a card put down above all others must not move them.
  const some = board.cards.length > 0;
  const floor = useMemo(() => (some ? Math.min(...board.cards.map((c) => c.y)) : 0), [board.id, plain, some]);
  const low = plain && !phone ? 0.6 : 1;
  const cards = board.cards.flatMap((card) => {
    const entity = entityOf(ws.state, card.entity_id);
    return entity ? [{ entity, x: moved[card.entity_id]?.x ?? card.x, y: moved[card.entity_id]?.y ?? floor + (card.y - floor) * low }] : [];
  });
  const tops = phone ? null : spread(cards.filter((c) => !moved[c.entity.id]).map((c) => ({ id: c.entity.id, x: c.x, y: c.y, w: W, h: heights[c.entity.id] ?? 120 })));
  const nodes = phone
    ? [...cards].sort((a, b) => rank(a.entity) - rank(b.entity)).map((n, i, all) => ({ ...n, x: (i % 2) * 290,
      y: all.slice(0, i).filter((_, j) => j % 2 === i % 2).reduce((y, above) => y + (heights[above.entity.id] ?? 120) + 26, 0) }))
    : cards.map((c) => ({ ...c, y: tops?.get(c.entity.id) ?? c.y })); // the one being dragged goes where the pointer is
  const runs = ws.snap.snapshot?.runs ?? [];
  const project = ws.snap.projects.find((p) => p.project_id === projectId);

  // The saved positions have caught up with what was dragged.
  useEffect(() => { setMoved({}); setHeld((now) => (now?.stage === "in" || now?.stage === "gone" ? null : now)); }, [ws.state._computed.revision]);

  useLayoutEffect(() => {
    const next: Record<string, number> = {};
    for (const el of world.current?.querySelectorAll<HTMLElement>("[data-card]") ?? []) next[el.dataset.card!] = el.offsetHeight;
    setHeights((old) => (JSON.stringify(old) === JSON.stringify(next) ? old : next));
  });

  // The order of tasks: only while a batch in which something waits for something is open, and not folded away.
  const [folded, setFolded] = useState(() => localStorage.getItem("bswat-order"));
  const [lit, setLit] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const order = useMemo(() => orderOf(runs, phone ? 2 : 4, phone ? PHONE_W : undefined), [runs, phone]);
  const showOrder = folded === null ? !phone : folded === "open"; // a phone keeps its room for the cards until asked
  const spot = useRef<{ on: string; x: number; y: number } | null>(null);
  const group = useMemo((): Box | null => {
    if (!order || !showOrder || !nodes.length || !Object.keys(heights).length) { spot.current = null; return null; }
    const boxes = nodes.map((n) => ({ x: n.x, y: n.y, w: W, h: heights[n.entity.id] ?? 120, id: n.entity.id, kind: n.entity.kind }));
    const on = `${board.id} ${phone}`;
    const last = spot.current?.on === on ? spot.current : null;
    let at: { x: number; y: number };
    if (phone) at = { x: 0, y: Math.max(...boxes.map((b) => b.y + b.h)) + 26 };
    else if (dragging && last) at = last; // it makes room when the card is put down, not under way
    else at = freeSpot(order, boxes, boxes.find((b) => b.kind === "project") ?? boxes[0]!, board.edges.flatMap((e) => {
      const [a, b] = [boxes.find((x) => x.id === e.source), boxes.find((x) => x.id === e.target)];
      return a && b ? [edgePath(a, b)] : [];
    }), last);
    spot.current = { on, x: at.x, y: at.y };
    return { x: at.x, y: at.y, w: order.w, h: order.h };
  }, [order, showOrder, nodes, heights, phone, dragging, board]);

  const fit = useCallback((animate: boolean) => {
    const frame = area.current?.getBoundingClientRect();
    if (!frame?.width || !nodes.length || !Object.keys(heights).length) return;
    const { width } = frame;
    const height = frame.height - covered.bottom - covered.top;
    const [left, top] = [Math.min(...nodes.map((n) => n.x), group?.x ?? Infinity), Math.min(...nodes.map((n) => n.y), group?.y ?? Infinity)];
    const right = Math.max(...nodes.map((n) => n.x + W), group ? group.x + group.w : -Infinity);
    const bottom = Math.max(...nodes.map((n) => n.y + (heights[n.entity.id] ?? 120)), group ? group.y + group.h : -Infinity);
    // A phone keeps the cards readable: they fill the width, and what is below is a swipe away.
    const k = Math.min(1.1, (width - (width < 640 ? 28 : 48)) / (right - left), phone ? 1.1 : (height - 48) / (bottom - top));
    if (animate) ease();
    own.current = false;
    lent.current = null;
    setView({ k, x: (width - (right - left) * k) / 2 - left * k, y: covered.top + Math.max(phone ? 60 : 0, (height - (bottom - top) * k) / 2) - top * k });
  }, [nodes, heights, group, covered.bottom, covered.top, phone]);

  const shape = group ? `${group.x} ${group.y} ${group.w} ${group.h}` : "";
  const shown = useRef({ shape, asked: false });
  // Fit once per canvas, when the cards are measured; after that the view belongs to the operator.
  const fitted = useRef("");
  useLayoutEffect(() => {
    const now = `${board.id} ${phone}`;
    if (fitted.current !== now && Object.keys(heights).length) { fitted.current = now; shown.current.shape = shape; fit(false); }
  }, [board.id, phone, heights, fit]);

  // The task order comes, goes or grows: all of it stays in sight, unless the operator has chosen a view.
  useLayoutEffect(() => {
    if (shown.current.shape === shape) return;
    const { asked } = shown.current;
    shown.current = { shape, asked: false };
    if (phone) { if (asked && group) { ease(); setView((v) => ({ ...v, y: 60 - group.y * v.k })); } } else if (asked || !own.current) fit(true);
  }, [shape]);
  const fold = (open: boolean) => {
    localStorage.setItem("bswat-order", open ? "open" : "folded");
    shown.current.asked = true;
    setFolded(open ? "open" : "folded");
    setLit(null);
    if (!open) document.querySelector<HTMLElement>("#zoom [aria-pressed]")?.focus();
  };

  // The canvas gets wider or narrower, the box to write in comes or goes: all cards stay in sight. A view the operator
  // chose is only moved as far as the card that was opened needs, and back afterwards.
  const nudge = (animate: boolean) => {
    const node = selected && !phone && own.current ? nodes.find((n) => n.entity.id === selected) : undefined;
    if (!node) return;
    const base = lent.current?.base ?? view.x;
    const by = Math.max(0, base + (node.x + W) * view.k - (area.current!.offsetWidth - 20));
    if (!by && !lent.current) return;
    lent.current = { base, by };
    if (animate) ease();
    setView((v) => ({ ...v, x: base - by }));
  };
  const latest = useRef({ fit, nudge, remove });
  latest.current = { fit, nudge, remove };
  const room = `${covered.top} ${covered.bottom}`;
  const had = useRef(room);
  useLayoutEffect(() => { if (had.current !== room) { had.current = room; if (!own.current) latest.current.fit(true); } }, [room]);
  useEffect(() => {
    let first = true;
    const seen = new ResizeObserver(() => { if (first) first = false; else if (own.current) latest.current.nudge(false); else latest.current.fit(false); });
    seen.observe(area.current!);
    return () => seen.disconnect();
  }, []);
  useEffect(() => {
    const back = lent.current;
    if (selected || !back) { nudge(true); return; }
    lent.current = null;
    ease(); setView((v) => ({ ...v, x: back.base }));
  }, [selected, phone]);

  const zoom = (factor: number, x: number, y: number) => { mine(); setView((v) => {
    const k = Math.max(0.3, Math.min(2, v.k * factor));
    return { k, x: x - ((x - v.x) * k) / v.k, y: y - ((y - v.y) * k) / v.k };
  }); };
  useEffect(() => {
    const el = area.current!;
    const wheel = (e: WheelEvent) => {
      e.preventDefault();
      const r = el.getBoundingClientRect();
      zoom(Math.exp(-e.deltaY / 600), e.clientX - r.left, e.clientY - r.top);
    };
    el.addEventListener("wheel", wheel, { passive: false }); // React's own wheel listener is passive
    return () => el.removeEventListener("wheel", wheel);
  }, []);

  // The keyboard reaches what is out of sight: the view goes there. The browser would scroll the page's frame instead, chat and all.
  const reach = (el: HTMLElement) => requestAnimationFrame(() => {
    const frame = area.current?.parentElement;
    if (!frame) return;
    frame.scrollTo(0, 0);
    if (!el.matches(":focus-visible")) return;
    const [r, f] = [el.getBoundingClientRect(), frame.getBoundingClientRect()];
    const by = (from: number, to: number, low: number, high: number) => (from < low ? low - from : to > high ? Math.max(high - to, low - from) : 0);
    const [dx, dy] = [by(r.left, r.right, f.left + 20, f.right - 20), by(r.top, r.bottom, f.top + 20, f.bottom - covered.bottom - 20)];
    if (dx || dy) { mine(); setView((v) => ({ ...v, x: v.x + dx, y: v.y + dy })); }
  });

  /** Back to where it was picked up; nothing was saved. */
  const putBack = (id: string) => { setDragging(false); setHeld((now) => (now?.id === id ? null : now)); setMoved(({ [id]: _, ...others }) => others); };
  /** Let go over the bin: the card goes into it (`into`) and off the canvas, as with the Delete key, or comes back when it has to stay. */
  const throwAway = async (entity: Entity, into: { x: number; y: number } | null) => {
    if (into) {
      setMoved((old) => ({ ...old, [entity.id]: into }));
      setHeld((now) => (now?.id === entity.id ? { ...now, stage: "in" } : now));
      if (!window.matchMedia("(prefers-reduced-motion: reduce)").matches) await new Promise((done) => setTimeout(done, BIN_TAKES));
    }
    if (!(await latest.current.remove(entity))) { putBack(entity.id); return; }
    setDragging(false);
    setHeld((now) => (now?.id === entity.id ? { ...now, stage: "gone" } : now)); // another card may be in the hand by now
  };

  const press = (e: Pointer) => {
    const target = e.target as HTMLElement;
    const node = target.closest("[data-task]"); // a press on a task opens it, a pull moves the view: on a phone they fill the width
    if (e.button !== 0 || (!node && target.closest("button, a, textarea, input, select, form"))) return;
    const id = target.closest<HTMLElement>("[data-card]")?.dataset.card;
    const from = { x: e.clientX, y: e.clientY };
    const card = id !== undefined && !phone && !PHONE ? nodes.find((n) => n.entity.id === id)! : null;
    const start = card ?? view;
    let at: { x: number; y: number } | null = null;
    // The bin, in pixels of the screen; it comes when the drag has gone on for a while.
    const frame = area.current!.getBoundingClientRect();
    const bin = binBox(frame.height, covered.bottom);
    const spot = (p: { x: number; y: number }) => ({ x: p.x - frame.left, y: p.y - frame.top });
    const outline = (p: { x: number; y: number }): Box => ({ x: view.x + p.x * view.k, y: view.y + p.y * view.k, w: W * view.k, h: (heights[id!] ?? 120) * view.k });
    const isOver = binWatch(bin, spot(from), outline(start));
    let [last, over, there] = [from, false, false];
    let timer: ReturnType<typeof setTimeout> | undefined;
    const hold = () => { if (card && there) setHeld({ id: card.entity.id, stage: over ? "over" : "near", stays: planners.has(card.entity.id) ? "plans" : card.entity.kind === "project" ? "project" : null,
      grab: { x: (from.x - frame.left - view.x) / view.k - start.x, y: (from.y - frame.top - view.y) / view.k - start.y } }); };
    const move = (m: globalThis.PointerEvent) => {
      const [dx, dy] = [m.clientX - from.x, m.clientY - from.y];
      if (!at && Math.hypot(dx, dy) < 5) return;
      if (card && !at) timer = setTimeout(() => { there = true; hold(); }, BIN_AFTER);
      const scale = card ? view.k : 1;
      const next = { x: start.x + dx / scale, y: start.y + dy / scale };
      at = next;
      last = { x: m.clientX, y: m.clientY };
      if (card) {
        setDragging(true);
        setMoved((old) => ({ ...old, [card.entity.id]: next }));
        const now = isOver(spot(last), outline(next));
        if (now !== over) { over = now; hold(); }
      } else { mine(); setView((v) => ({ ...v, ...next })); }
    };
    const quit = () => {
      clearTimeout(timer);
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", end);
      window.removeEventListener("pointercancel", end);
      window.removeEventListener("keydown", escape, true);
    };
    const escape = (k: KeyboardEvent) => {
      if (k.key !== "Escape" || !card || !at) return;
      k.preventDefault();
      k.stopImmediatePropagation(); // the page's own Escape closes something; `isCovered` keeps it off when it comes first
      quit();
      putBack(card.entity.id);
    };
    const end = (up: globalThis.PointerEvent) => {
      quit();
      if (card && at) {
        if (up.type !== "pointerup") { putBack(card.entity.id); return; }
        if (there && over) {
          const [to, hand] = [middleOf(bin), spot(last)];
          const stays = planners.has(card.entity.id) || card.entity.kind === "project";
          void throwAway(card.entity, stays ? null : { x: at.x + (to.x - hand.x) / view.k, y: at.y + (to.y - hand.y) / view.k });
          return;
        }
      }
      setDragging(false);
      setHeld(null);
      if (node) {
        const swallow = (c: MouseEvent) => { c.stopPropagation(); c.preventDefault(); };
        if (at) { window.addEventListener("click", swallow, { capture: true, once: true }); setTimeout(() => window.removeEventListener("click", swallow, true)); }
        return;
      }
      if (!at) { if (up.type === "pointerup") onSelect(id && id !== selected ? id : null); return; }
      if (card) {
        const place = { x: Math.round(at.x), y: Math.round(floor + (at.y - floor) / low) };
        saveCards(board.id, { [card.entity.id]: place }).then(desk.refresh, (err: Error) => { setMoved({}); say(err.message, true); });
      }
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", end);
    window.addEventListener("pointercancel", end);
    window.addEventListener("keydown", escape, true);
  };

  const box = (id: string): Box | null => {
    const node = nodes.find((n) => n.entity.id === id);
    if (held?.id === id && (held.stage === "in" || held.stage === "gone")) return null; // its lines go with it
    return node ? { x: node.x, y: node.y, w: W, h: heights[id] ?? 120 } : null;
  };
  const brainFor = (entity?: Entity) => ws.brains.find((b) => b.brain_id === entity?.brain_id && !b.revoked_at);
  const given = new Set(board.edges.filter((e) => e.permission === "delegate" && brainFor(entityOf(ws.state, e.source))).map((e) => e.target));
  const lines = board.edges.flatMap((edge): Line[] => {
    const [a, b, from, to] = [box(edge.source), box(edge.target), entityOf(ws.state, edge.source), entityOf(ws.state, edge.target)];
    if (!a || !b || !from || !to) return [];
    const line = (kind: Line["kind"], entity: Entity, state: LineState): Line[] => [{ id: edge.id, d: edgePath(a, b), kind, agent: entity.agent_id ?? entity.id, planner: from.brain_id, step: brainFor(from)?.turn?.step, state }];
    const agent = from.agent_id ?? from.id;
    if (edge.permission === "delegate") return line("give", to, plannerLine(brainFor(from), to.agent_id ?? to.id, projectId, runs, ws.inbox));
    if (to.kind === "env") return line("other", from, envLine(agent, to.id, ws.snap.env_locks));
    if (to.project_id === projectId) return line("project", from, projectLine(agent, runs, ws.inbox, given.has(from.id)));
    return line("other", from, otherLine(agent, to.project_id, ws.snap));
  });
  const wires = useWires({ board, desk, lines, box, view, area, phone: phone || PHONE, planners, undo });
  const [away, setAway] = useState(document.hidden);
  useEffect(() => {
    const seen = () => setAway(document.hidden);
    document.addEventListener("visibilitychange", seen);
    return () => document.removeEventListener("visibilitychange", seen);
  }, []);
  const far = farOf(view.k);
  const usedBy = (id: string, entity: Entity) => { const n = tokensUsed(runs, id, entity.brain_id); return n ? `${shortCount(n)} token` : ""; };
  const going = runs.flatMap((r) => r.tasks).filter((t) => RUNNING.includes(t.status)).map((t) => t.target_agent);
  const busyNow = (entity: Entity, mine: boolean) => (mine ? false : going.includes(entity.agent_id ?? entity.id) || Boolean(brainFor(entity)?.turn));

  return (
    <>
      <div id="cv" ref={area} inert={hidden} className={away || hidden ? "still" : ""} onPointerDown={press} onFocus={(e) => reach(e.target)} style={{ backgroundPosition: `${view.x}px ${view.y}px` }}>
        <div id="world" ref={world} className={`${glide ? "ez" : ""} ${plain ? "atrest" : ""} ${dragging ? "held" : "gliding"} ${wires.pulling ? "pulling" : ""}`} data-far={far || undefined} style={{ transform: `translate(${view.x}px,${view.y}px) scale(${view.k})` }}>
          <Lines lines={lines} events={events.drawn} far={far} lit={lights && !away} runs={runs}
            cards={[...nodes.map((n) => ({ x: n.x, y: n.y, w: W, h: heights[n.entity.id] ?? 120 })), ...(group ? [group] : [])]} />
          {order && group && <TaskOrder order={order} at={group} desk={desk} lit={lit} onLit={setLit} onFold={() => fold(false)} />}
          {nodes.map(({ entity, x, y }) => {
            const worker = ws.snap.workers.find((w) => w.agent_id === (entity.agent_id ?? entity.id));
            const brain = brainFor(entity);
            const mine = entity.kind === "project" && entity.project_id === projectId;
            const id = entity.agent_id ?? entity.id;
            const items = entity.kind === "agent" || mine ? itemsFor(entity, ws.inbox, runs.flatMap((r) => r.tasks)) : [];
            const ended = [...events.ended].reverse().find((c) => (entity.kind === "agent" ? c.agent === id && c.kind !== "handover" : mine && !c.agent));
            const body = { desk, runs, items, ended, onOpen: () => onSelect(entity.id) };
            const checks = (mine && project?.config.default_verification_commands || []).map((c) => c.cmd);
            const point = order && group && entity.kind === "agent" ? (on: boolean) => () => setLit(on ? id : null) : undefined;
            return (
              <div key={entity.id} {...wires.mark(entity)} data-card={entity.id} data-bin={held?.id === entity.id ? held.stays && held.stage === "over" ? "no" : held.stage : undefined} tabIndex={0} role="group" aria-label={entity.name}
                className={`card ${entity.kind === "agent" || mine ? "live" : ""} ${mine ? `proj ${several ? "many" : ""}` : ""} ${selected === entity.id ? "sel" : ""} ${items.length || (mine && deliver) ? "asks" : ""} ${busyNow(entity, mine) ? "busy" : ""} ${point && lit === id ? "kin" : ""}`}
                style={{ left: x, top: y, "--kin": entity.kind === "agent" ? `var(--p-${productOf(entity, worker)})` : "var(--p-place)", "--grab": held?.id === entity.id ? `${held.grab.x}px ${held.grab.y}px` : undefined } as React.CSSProperties}
                onMouseEnter={point?.(true)} onMouseLeave={point?.(false)} onFocus={point?.(true)} onBlur={point?.(false)}
                onKeyDown={(e) => { if (e.key === "Enter" && e.target === e.currentTarget) onSelect(entity.id); }}>
                {entity.kind === "agent" ? <div className="head"><AgentMark entity={entity} worker={worker} />
                  <div><h3>{entity.name}</h3><p>{brain ? T("规划者", "Orchestrator") : usedBy(id, entity) || T("执行者", "Works on tasks")}</p></div>
                  <QuotaRing worker={worker} /></div>
                  : <div className="head"><span className="mark place"><Icon name={entity.kind === "project" ? "folder" : "machine"} /></span>
                    <div><h3>{entity.name}</h3><p className="role">{mine ? <>{!several && <span title={T("交付到这个分支", "Delivered to this branch")}><Icon name="branch" size={12} />{project?.config.git.protected_branches[0]}</span>}
                      {checks.length ? <span title={[T("每个任务都要通过的检查", "What every task has to pass"), ...checks].join("\n")}><Icon name="flask" size={12} />{T(`${checks.length} 条检查`, `${checks.length} ${checks.length === 1 ? "check" : "checks"}`)}</span> : <span>{T("还没有验收命令", "No check command yet")}</span>}</>
                      : entity.kind === "project" ? T("项目", "Project") : <span>{envWhere(entity, ws.nodes)}</span>}</p></div></div>}
                {entity.kind === "agent" && !PHONE && <Knobs entity={entity} worker={worker} desk={desk} />}
                {entity.kind === "agent" ? <AgentBody {...body} plain={plain} entity={entity} worker={worker} brain={brain} />
                  : mine ? <ProjectBody {...body} project={project} delivery={delivery} deliver={deliver} plain={plain} />
                    : entity.kind === "env" && envCard(entity, ws.snap.env_locks, (a) => agentName(desk, a)).lines.map((line) => <div key={line.text} className={`st ${line.tone}`} title={[line.text, line.why].filter(Boolean).join("\n")}><i /><span>{line.text}</span></div>)}
                {wires.handle(entity)}
              </div>
            );
          })}
          {wires.layer}
        </div>
      </div>
      {!PHONE && <button id="add" type="button" className="ghost" onClick={() => setAdding(true)}><Icon name="plus" size={14} />{T("添加", "Add")}</button>}
      {adding && <AddToCanvas desk={desk} onClose={() => setAdding(false)} />}
      {!phone && <Bin held={held} covered={covered.bottom} />}
      <div id="zoom">
        <button type="button" className="ghost only" onClick={() => zoom(0.8, 300, 300)} aria-label={T("缩小", "Zoom out")}>−</button>
        <button type="button" className="ghost only" onClick={() => zoom(1.25, 300, 300)} aria-label={T("放大", "Zoom in")}><Icon name="plus" size={14} /></button><i />
        <button type="button" className="ghost" onClick={() => fit(true)}>{T("看全部", "Fit")}</button>
        {order && <button type="button" className="ghost" aria-pressed={showOrder} onClick={() => fold(!showOrder)}>{T("任务先后", "Task order")}</button>}
      </div>
    </>
  );
}
