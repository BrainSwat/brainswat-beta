// The steps agents report, as they arrive. A reading of the Broker comes seconds later and holds only the newest one, so
// whoever shows a step live listens here; the readings stay the truth about where a task stands.
import { useEffect, useRef, useState } from "react";

export interface Step { task: string; attempt: number | null; text: string; at: string }

/** The step in an event of the stream: something the agent did. Stages of the Worker (getting the code, checks) are no steps of it. */
export function stepOf(data: string | undefined): Step | null {
  if (!data) return null;
  try {
    const event = JSON.parse(data) as { event_type?: string; task_id?: string; attempt_no?: number; occurred_at?: string; summary?: string; payload?: { stage?: string } };
    if (event.event_type !== "task.progress" || event.payload?.stage !== "EXECUTING_AGENT" || !event.task_id || !event.summary) return null;
    return { task: event.task_id, attempt: event.attempt_no ?? null, text: event.summary, at: event.occurred_at ?? "" };
  } catch { return null; }
}

const KEPT = 3;
const kept = new Map<string, Step[]>();
const hearers = new Set<(step: Step, late: boolean) => void>();
/** `late`: it happened while the page was not listening. It is known, but it is no news. */
export function report(step: Step, late = false): void {
  kept.set(step.task, [...(kept.get(step.task) ?? []).filter((s) => s.attempt === step.attempt), step].slice(-KEPT));
  for (const hear of [...hearers]) hear(step, late);
}
/** The last steps of a task in this attempt, the newest last. */
export const lastSteps = (task: string, attempt: number): Step[] => (kept.get(task) ?? []).filter((s) => s.attempt === attempt);

/** Draws again when a task reports a step, at most once a second. Returns how often: 0 is what was there when it was first shown. */
export function useSteps(task: string): number {
  const [n, setN] = useState(0);
  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    let drawn = 0;
    const hear = (step: Step) => {
      if (step.task !== task || timer) return;
      timer = setTimeout(() => { timer = undefined; drawn = Date.now(); setN((old) => old + 1); }, Math.max(0, drawn + 1000 - Date.now()));
    };
    hearers.add(hear);
    return () => { hearers.delete(hear); clearTimeout(timer); };
  }, [task]);
  return n;
}

/** A light on a line runs once for a step that was really reported, and again at the earliest after this many milliseconds. */
export const LIGHT_EVERY = 4000;
export const mayRun = (last: number, now: number): boolean => now - last >= LIGHT_EVERY;
/** Counts the runs of a light: for the steps that are `mine`, and whenever `beat` (the latest step of a planner's turn) changes.
 *  Nothing runs while `on` is false or the page is out of sight, and nothing is made up for later. */
export function useLight(on: boolean, mine: ((step: Step) => boolean) | null, beat?: string | null): number {
  const [n, setN] = useState(0);
  const now = useRef({ on, mine, last: 0, beat });
  now.current.on = on;
  now.current.mine = mine;
  const run = useRef(() => {
    const at = Date.now();
    if (!now.current.on || document.hidden || !mayRun(now.current.last, at)) return;
    now.current.last = at;
    setN((old) => old + 1);
  }).current;
  useEffect(() => {
    const hear = (step: Step, late: boolean) => { if (!late && now.current.mine?.(step)) run(); };
    hearers.add(hear);
    return () => { hearers.delete(hear); };
  }, [run]);
  useEffect(() => {
    if (now.current.beat === beat) return;
    now.current.beat = beat;
    if (beat) run();
  }, [beat, run]);
  return n;
}
