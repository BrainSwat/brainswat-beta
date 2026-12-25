// The small marks a state is drawn with, on the canvas and wherever else a task's progress is shown.
import { useEffect, useRef } from "react";
import { stepsOf, type Phase } from "./flow";
import { T, clock } from "./i18n";
import { ArrowLeft, ArrowRight, Check, Clock, Download, Eye, FlaskConical, GitMerge, Minus, Pencil, Undo2, X, type LucideIcon } from "lucide-react";
import { State } from "./State";
import { STATE_LOOK, STEP_LOOK, type Glyph } from "./stages";
import type { Task } from "./types";

const DRAWN: Record<Exclude<Glyph, "you">, LucideIcon> = { taken: Download, work: Pencil, check: FlaskConical, review: Eye, merge: GitMerge, ok: Check, bad: X, hold: Clock, back: Undo2, hand: ArrowRight, in: ArrowLeft, stop: Minus };
/** Your turn is the same shape everywhere: a person in an orange disc (`State`). */
export function Mark({ glyph, size = 12 }: { glyph: Glyph; size?: number }) {
  if (glyph === "you") return <State is="you" size={size + 4} />;
  const Drawn = DRAWN[glyph];
  return <Drawn className="g" size={size} strokeWidth={2.2} aria-hidden="true" />;
}

// One timer for every running clock, writing the text itself: a second that passes redraws no card.
const clocks = new Set<() => void>();
let beat: ReturnType<typeof setInterval> | undefined;
const tickAll = () => { if (!document.hidden) for (const tick of clocks) tick(); };
export function elapsed(from: string, now = Date.now()): string {
  const sec = Math.max(0, Math.floor((now - Date.parse(from)) / 1000)) || 0;
  const two = (n: number) => String(n).padStart(2, "0");
  return sec < 3600 ? `${Math.floor(sec / 60)}:${two(sec % 60)}` : `${Math.floor(sec / 3600)}:${two(Math.floor(sec / 60) % 60)}:${two(sec % 60)}`;
}
export function Since({ at, label }: { at: string | null | undefined; label: string }) {
  const el = useRef<HTMLTimeElement>(null);
  useEffect(() => {
    if (!at) return;
    const tick = () => { if (el.current) el.current.textContent = elapsed(at); };
    tick();
    clocks.add(tick);
    beat ??= setInterval(tickAll, 1000);
    return () => { clocks.delete(tick); if (!clocks.size) { clearInterval(beat); beat = undefined; } };
  }, [at]);
  return at ? <time ref={el} className="since" title={T(`${label}，${clock(at)} 开始`, `${label}, since ${clock(at)}`)} /> : null;
}

/** The steps of a task as a row of dots: behind it, in hand, still to come. */
export function Rail({ task, now, small }: { task: Task; now: Phase; small?: boolean }) {
  const steps = stepsOf(task);
  const done = now.mood === "ok";
  const at = done ? steps.length - 1 : now.step;
  const label = at < 0 ? T("还没有开始", "Not started") : done ? T("全部做完", "All steps done") : T(`第 ${at + 1} 步，共 ${steps.length} 步：${STEP_LOOK[steps[at]!].say()}`, `Step ${at + 1} of ${steps.length}: ${STEP_LOOK[steps[at]!].say()}`);
  return <span className={`rail m-${now.mood} ${small ? "small" : ""}`} role="img" aria-label={label}>
    {steps.map((step, i) => {
      const here = i === at;
      return <span key={step} className={here ? "at" : i < at ? "past" : ""} title={small ? undefined : STEP_LOOK[step].say()}>
        {here && !small && <Mark glyph={done ? "ok" : now.mood === "you" ? "you" : now.mood === "run" ? STEP_LOOK[step].glyph : STATE_LOOK[now.is].glyph} />}</span>;
    })}
  </span>;
}
