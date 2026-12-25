// The middle of the window: the canvas, changes, a delivery and files are tabs in it, in one row or in two beside each other.
import { ContextMenu } from "@base-ui/react/context-menu";
import { Tabs } from "@base-ui/react/tabs";
import { DndContext, DragOverlay, PointerSensor, pointerWithin, useDroppable, useSensor, useSensors, type DragEndEvent } from "@dnd-kit/core";
import { SortableContext, horizontalListSortingStrategy, useSortable } from "@dnd-kit/sortable";
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { Group, Panel, Separator } from "react-resizable-panels";
import { State, type Stand } from "./State";
import { Tip } from "./controls";
import { plays } from "./fileKind";
import { T } from "./i18n";
import { Icon } from "./icons";
import { CANVAS, close, closeOthers, isTwo, join, move, pin, show, split, tabsOf, type Layout, type Tab } from "./tabs";
import { useSay } from "./ui";

/** What a tab is called and what stands before its name. */
export interface Face { name: string; icon: ReactNode; title?: string; note?: string }
type Change = (how: (now: Layout) => Layout) => void;
export const tooTight = (): string => T("太窄了，放不下两栏", "Too narrow for two");

const Looks = ({ face }: { face: Face }) => <>{face.icon}<span>{face.name}</span>{face.note && <em>{face.note}</em>}</>;

function One({ tab, face, right, two, still, stays, set }: { tab: Tab; face: Face; right: boolean; two: boolean; still: boolean; stays: (id: string) => boolean; set: Change }) {
  const fixed = tab.id === CANVAS.id, held = stays(tab.id);
  const { setNodeRef, listeners, transform, transition, isDragging } = useSortable({ id: tab.id, disabled: fixed || still });
  const shut = () => set((l) => close(l, tab.id));
  const box = <div ref={setNodeRef} className={`tab ${tab.temp ? "temp" : ""} ${isDragging ? "away" : ""} ${fixed ? "fixed" : held ? "" : "shuts"}`} style={{ transform: transform ? `translateX(${transform.x}px)` : undefined, transition }} {...listeners}
    onDoubleClick={() => set((l) => pin(l, tab.id))} onMouseDown={(e) => { if (e.button === 1) e.preventDefault(); }} onAuxClick={(e) => { if (e.button === 1 && !fixed && !held) shut(); }}>
    <Tabs.Tab value={tab.id} title={[face.title, tab.temp && T("临时标签，双击留住", "Opened for a look: double-click to keep it")].filter(Boolean).join("\n") || undefined}><Looks face={face} /></Tabs.Tab>
    {!fixed && !held && <button type="button" className="shutit" aria-label={T(`关闭 ${face.name}`, `Close ${face.name}`)} tabIndex={-1} onPointerDown={(e) => e.stopPropagation()} onClick={shut}><Icon name="close" size={12} /></button>}</div>;
  if (fixed) return box;
  const item = (label: string, how: (l: Layout) => Layout, off = false) => <ContextMenu.Item className="item" disabled={off} onClick={() => set(how)}><span className="grow">{label}</span></ContextMenu.Item>;
  return <ContextMenu.Root><ContextMenu.Trigger render={box} /><ContextMenu.Portal><ContextMenu.Positioner className="pos"><ContextMenu.Popup className="pop">
    {tab.temp && item(T("留住这个标签", "Keep this tab"), (l) => pin(l, tab.id))}
    {item(right ? T("移到左边", "Move to the left") : two ? T("移到右边", "Move to the right") : T("在右边分屏", "Open on the right"), (l) => move(l, tab.id, right ? 0 : 1), still)}<ContextMenu.Separator className="sep" />
    {item(T("关闭", "Close"), (l) => close(l, tab.id), held)}{item(T("关闭其他", "Close the others"), (l) => closeOthers(l, tab.id, stays))}
  </ContextMenu.Popup></ContextMenu.Positioner></ContextMenu.Portal></ContextMenu.Root>;
}

function Drop({ id, half }: { id: string; half?: boolean }) {
  const { setNodeRef, isOver } = useDroppable({ id });
  return <div ref={setNodeRef} className={`drop ${half ? "half" : ""} ${isOver ? "over" : ""}`}><span>{half ? T("放到右边", "Put on the right") : T("放到这里", "Put here")}</span></div>;
}

/** The tabs of one side. With more than fit, the one in front stays in sight, and the wheel moves the row. */
function Row({ label, on, count, children }: { label: string; on: string; count: number; children: ReactNode }) {
  const row = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const el = row.current!;
    const keep = () => {
      const tab = el.querySelector("[aria-selected=true]")?.closest<HTMLElement>(".tab"), first = el.firstElementChild as HTMLElement | null;
      if (!tab || tab === first) return;
      const from = tab.getBoundingClientRect().left - el.getBoundingClientRect().left, fixed = first?.classList.contains("fixed") ? first.offsetWidth + 2 : 0;
      if (from < fixed) el.scrollLeft += from - fixed;
      else if (from + tab.offsetWidth > el.clientWidth) el.scrollLeft += from + tab.offsetWidth - el.clientWidth;
    };
    keep();
    const seer = new ResizeObserver(keep); // the gutter or the window made it narrower
    seer.observe(el);
    return () => seer.disconnect();
  }, [on, count]);
  useEffect(() => {
    const el = row.current!;
    const wheel = (e: WheelEvent) => { if (el.scrollWidth > el.clientWidth && Math.abs(e.deltaY) > Math.abs(e.deltaX)) { e.preventDefault(); el.scrollLeft += e.deltaY; } };
    el.addEventListener("wheel", wheel, { passive: false }); // React's own wheel listener is passive
    return () => el.removeEventListener("wheel", wheel);
  }, []);
  return <Tabs.List ref={row} className="tabrow" aria-label={label} activateOnFocus>{children}</Tabs.List>;
}

/** `layout` is what is kept, `seen` what there is room for. `waits`: what the canvas would show, said on its tab while it is out
 *  of sight. `stays`: what may not be closed now. */
export function Middle({ layout, seen, set, tight, waits, stays, face, inert, children }: {
  layout: Layout; seen: Layout; set: Change; tight: boolean; waits: Stand | null; stays: (id: string) => boolean; face: (tab: Tab) => Face; inert: boolean; children: (tab: Tab) => ReactNode;
}) {
  const say = useSay();
  const [held, setHeld] = useState<Tab | null>(null);
  const [pulling, setPulling] = useState(false);
  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 5 } }));
  useEffect(() => {
    if (!pulling) return;
    const up = () => setPulling(false);
    window.addEventListener("pointerup", up);
    window.addEventListener("pointercancel", up);
    return () => { window.removeEventListener("pointerup", up); window.removeEventListener("pointercancel", up); };
  }, [pulling]);
  const two = isTwo(seen), still = isTwo(layout) !== two; // joined only for want of room: where a tab stands is not changed now
  const bare = tabsOf(seen).length === 1, canvasSeen = seen.on.includes(CANVAS.id);
  const drop = ({ active, over }: DragEndEvent) => {
    setHeld(null);
    if (!over || active.id === over.id) return;
    const [id, to] = [String(active.id), String(over.id)];
    set((l) => {
      if (to === "edge") return move(l, id, 1);
      const group = to.startsWith("pane-") ? Number(to.slice(5)) : l.groups.findIndex((g) => g.some((t) => t.id === to));
      if (group < 0 || (to.startsWith("pane-") && l.groups[group]?.some((t) => t.id === id))) return l;
      return move(l, id, group, to.startsWith("pane-") ? undefined : l.groups[group]!.findIndex((t) => t.id === to));
    });
  };
  const faceOf = (tab: Tab): Face => (tab.id === CANVAS.id && waits && !canvasSeen ? { ...face(tab), icon: <State is={waits} at={3} size={14} word={waits === "you" ? T("有事等你", "Something waits for you") : T("进行中", "In progress")} /> } : face(tab));
  const beside = T("在右边分屏", "Two beside each other");
  return <div id="mid" inert={inert} className={`${bare ? "" : "tabbed"} ${held || pulling ? "busy" : ""}`}>
    <DndContext sensors={sensors} collisionDetection={pointerWithin} onDragStart={({ active }) => setHeld(tabsOf(seen).find((t) => t.id === active.id) ?? null)} onDragCancel={() => setHeld(null)} onDragEnd={drop}
      accessibility={{ screenReaderInstructions: { draggable: "" }, announcements: { onDragStart: () => undefined, onDragOver: () => undefined, onDragEnd: () => undefined, onDragCancel: () => undefined } }}>
      <Group className="panes">{seen.groups.flatMap((group, i) => [
        i > 0 && <Separator key="bar" className="gutter" onPointerDown={() => setPulling(true)} />,
        <Panel key={i ? "right" : "left"} id={i ? "right" : "left"} minSize={280} defaultSize="50">
          <Tabs.Root className={`pane ${two && seen.focus === i ? "focus" : ""}`} value={seen.on[i]} onValueChange={(v) => set((l) => show(l, String(v)))}
            onPointerDownCapture={() => { if (two && layout.focus !== i) set((l) => (l.focus === i || i >= l.groups.length ? l : { ...l, focus: i })); }}>
            {!bare && <div className="strip"><SortableContext items={group.map((t) => t.id)} strategy={horizontalListSortingStrategy}>
              <Row label={i ? T("右边的标签", "Tabs on the right") : T("标签", "Tabs")} on={seen.on[i]!} count={group.length}>{group.map((t) => <One key={t.id} tab={t} face={faceOf(t)} right={i > 0} two={two} still={still} stays={stays} set={set} />)}</Row></SortableContext>
              {!two && <Tip text={tight ? tooTight() : `${beside}  Ctrl \\`}><button type="button" className="ghost only" aria-label={beside} onClick={() => (tight ? say(tooTight()) : set(split))}><Icon name="halves" /></button></Tip>}
              {i > 0 && <Tip text={`${T("合成一栏", "Back to one")}  Ctrl \\`}><button type="button" className="ghost only" aria-label={T("合成一栏", "Back to one")} onClick={() => set(join)}><Icon name="whole" /></button></Tip>}</div>}
            <div className="bodies">{group.map((t) => <Tabs.Panel key={t.id} value={t.id} keepMounted={t.kind !== "file" || !plays(t.source.path)} className="body" tabIndex={-1}>{children(t)}</Tabs.Panel>)}
              {held && (two ? <Drop id={`pane-${i}`} /> : !tight && <Drop id="edge" half />)}</div>
          </Tabs.Root></Panel>])}</Group>
      <DragOverlay dropAnimation={null}>{held && <div className="tab lifted"><span className="inner"><Looks face={faceOf(held)} /></span></div>}</DragOverlay>
    </DndContext></div>;
}
