// A column that is pulled wider, narrower and shut. Dragging, the keys and the limits are react-resizable-panels'; here is
// when it folds, when it covers what is beside it, how it moves then, and what is told to the page.
import { useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { Group, Panel, Separator, usePanelRef } from "react-resizable-panels";
import { T } from "./i18n";
import { coverAt, type Limits } from "./width";

const BY_BUTTON = 260, BY_HAND = 220; // ms, only for folding and unfolding: a width that is dragged follows the pointer at once
const BLINK = 80; // what is in the column fades out before it changes its shape

/** `column` draws what stands in it, folded or not; `false` where there is no such column. `frame`: the element that is told
    the width at every moment, as `--<name>`, for what lies over the column instead of in it. `onEnd` hears of a change when
    the hand lets go, not before: what the page decides from it could end the drag. `cover`: pulled well past its widest,
    the column may cover the rest; `on`: it does now, and is pulled back by its far edge. The page is told in the middle of
    the drag how that looks (null: as it was decided), and draws it itself. */
export function Slide({ name, edge, limits: { min, max, rail }, width, open, still = false, label, column, restMin, frame, cover, onEnd, onReset, children }: {
  name: string; edge: "left" | "right"; limits: Limits; width: number; open: boolean; still?: boolean; label: string;
  column: ((folded: boolean, turning: boolean) => ReactNode) | false; restMin: number; frame?: RefObject<HTMLElement | null>;
  cover?: { on: boolean; tell: (over: boolean | null) => void };
  onEnd: (open: boolean | "over", width: number | null) => void; onReset: () => void; children: ReactNode;
}) {
  const id = `slide-${name}`;
  const box = useRef<HTMLDivElement>(null), panel = usePanelRef(), timer = useRef(0);
  const [folded, setFolded] = useState(!open); // as it stands, also in the middle of a drag
  const [rail_, setRail] = useState(!open);
  const is = useRef(!open), hand = useRef<{ at: number; from: number } | null>(null), wide = useRef(width);
  const over = useRef(false), own = useRef(false); // in a drag: it covers the rest; it is pulled back from there, which the library does not see
  wide.current = width;
  const exists = column !== false;
  const [first, setFirst] = useState({ exists, size: open ? width : rail });
  if (first.exists !== exists) setFirst({ exists, size: open ? width : rail }); // it comes back as it is wanted now

  const told = () => frame?.current ?? box.current;
  // To a tenth: shares of a width that changes come out a few thousandths apart, and the conversation would be laid out again for them.
  const live = (px: number) => frame?.current?.style.setProperty(`--${name}`, `${Math.round(px * 10) / 10}px`);
  const has = useRef(0); // what it takes now, folded or not; the page itself may be a step behind
  const measured = () => has.current || (panel.current?.getSize().inPixels ?? 0);
  const glide = (ms: number) => {
    told()?.style.setProperty("--slide", `${ms}ms`);
    box.current?.classList.add("glide");
    clearTimeout(timer.current);
    timer.current = window.setTimeout(() => { box.current?.classList.remove("glide"); told()?.removeAttribute("data-covering"); if (is.current) live(wide.current); }, ms + 20);
  };
  useEffect(() => () => clearTimeout(timer.current), []);
  useEffect(() => { const soon = setTimeout(() => setRail(folded), BLINK); return () => clearTimeout(soon); }, [folded]);

  useLayoutEffect(() => {
    if (is.current === !open) return; // the hand did it already
    is.current = !open;
    setFolded(!open);
    glide(BY_BUTTON);
    if (open) panel.current?.resize(wide.current); else panel.current?.collapse();
  }, [open]);
  useLayoutEffect(() => {
    if (!open || is.current || hand.current || Math.abs(measured() - width) <= 1) return;
    glide(BY_BUTTON);
    panel.current?.resize(width);
  }, [width, still]); // also under a column that has come to cover it, for when it comes back

  const moved = (layout: Record<string, number>) => {
    const all = box.current?.clientWidth ?? 0, share = layout[id];
    if (!all || share === undefined) return;
    const px = (share / 100) * all, now = px < (rail + min) / 2;
    has.current = px;
    if (now !== is.current) {
      is.current = now;
      setFolded(now);
      glide(hand.current ? BY_HAND : BY_BUTTON);
      if (hand.current) told()?.toggleAttribute(`data-${name}-shut`, now);
    }
    if (!now) live(px);
  };
  const ended = () => {
    const from = hand.current?.from, covers = over.current;
    hand.current = null;
    over.current = own.current = false;
    told()?.removeAttribute("data-pulling");
    told()?.removeAttribute(`data-${name}-shut`);
    cover?.tell(null);
    const px = measured();
    if (covers) onEnd("over", null);
    else if (is.current) onEnd(false, null);
    else if (from === undefined || Math.abs(px - from) > 1) onEnd(true, Math.round(px)); // a click changes nothing: the window may be squeezing it
  };
  /** The pointer asks for this width, in the middle of a drag. */
  const pulled = (want: number) => {
    const all = box.current?.clientWidth ?? 0, most = Math.min(max, all - restMin);
    if (cover && !is.current && (over.current ? want <= most : want >= coverAt(most, all))) {
      over.current = !over.current;
      told()?.setAttribute("data-covering", "");
      glide(BY_HAND);
      cover.tell(over.current);
    }
    if (!own.current || over.current) return;
    if (want < (rail + min) / 2) panel.current?.collapse(); else panel.current?.resize(Math.min(most, Math.max(min, want)));
  };
  const latest = useRef({ ended, pulled });
  latest.current = { ended, pulled };
  // Folded, it stays folded until the pointer is back at the smallest width; the library alone would open it at half of it.
  // It passes over an event that was prevented. Let go before that, and it stays as it is.
  useEffect(() => {
    const wants = (e: PointerEvent) => {
      const frame = box.current?.getBoundingClientRect();
      if (!hand.current || !frame) return null;
      const x = e.clientX - hand.current.at;
      return edge === "left" ? x - frame.left : frame.right - x;
    };
    const short = (e: PointerEvent) => {
      const want = wants(e);
      if (want === null || !is.current || want >= min) return false;
      e.preventDefault();
      return true;
    };
    const off = new AbortController(), first = { capture: true, signal: off.signal };
    window.addEventListener("pointermove", (e) => { const want = wants(e); if (want !== null && !short(e)) latest.current.pulled(want); }, first);
    window.addEventListener("pointerup", (e) => { if (short(e)) latest.current.ended(); }, first);
    // The library has had the event by now. It says nothing when the pointer was never moved.
    for (const over of ["pointerup", "pointercancel", "blur"]) window.addEventListener(over, () => { if (hand.current) latest.current.ended(); }, { signal: off.signal });
    return () => off.abort();
  }, [edge, min]);

  const side = column !== false && <Panel key={name} id={id} panelRef={panel} className="slid" style={{ overflow: "hidden" }} defaultSize={first.size} minSize={min} maxSize={max}
    collapsible collapsedSize={rail} collapsedThreshold={min / 2} groupResizeBehavior="preserve-pixel-size">{column(rail_, rail_ !== folded)}</Panel>;
  const hint = cover ? T("拖动调宽窄，拖过头会全屏或收起，双击恢复", "Drag to resize, further to cover the canvas or fold, double-click to reset") : T("拖动调宽窄，拖过头会收起，双击恢复", "Drag to resize, further to fold, double-click to reset");
  // A line of its own for either state: the library loses the panels beside one that is switched on later, and the arrow keys with them.
  const line = column !== false && <Separator key={still ? "still" : "line"} className={`grip ${still ? "still" : ""}`} aria-label={label} title={hint} disabled={still} disableDoubleClick onDoubleClick={onReset}
    onPointerDown={(e) => { if (still || e.button) return; hand.current = { at: e.clientX - e.currentTarget.getBoundingClientRect().left, from: measured() }; told()?.setAttribute("data-pulling", ""); }} />;
  const rest = <Panel key="rest" id={`${id}-rest`} minSize={restMin} style={{ overflow: "visible" }}>{children}</Panel>;
  const back = cover?.on && <div className="grip back" title={hint} aria-hidden="true" onDoubleClick={onReset} onPointerDown={(e) => {
    if (e.button) return;
    e.preventDefault();
    const at = e.currentTarget.getBoundingClientRect();
    hand.current = { at: e.clientX - (edge === "left" ? at.right : at.left), from: -1 };
    over.current = own.current = true;
    told()?.setAttribute("data-pulling", "");
  }} />;
  return <><Group elementRef={box} className="slide" style={{ overflow: "visible" }} resizeTargetMinimumSize={{ coarse: 10, fine: 10 }} onLayoutChange={moved}
    onLayoutChanged={(_, { isUserInteraction }) => { if (isUserInteraction) ended(); }}>{edge === "left" ? [side, line, rest] : [rest, line, side]}</Group>{back}</>;
}
