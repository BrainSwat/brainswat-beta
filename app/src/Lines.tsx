// The lines between the cards while work goes on: a calm line at rest, a light running along it once for every step at work, a mark in its
// middle for every other state, and a line drawn once when something is handed over, handed in or merged.
import { useEffect, useRef, useState } from "react";
import { changes, inStep, newlyAsked, type Change, type Flow, type LineState } from "./flow";
import { T } from "./i18n";
import { Mark } from "./Marks";
import { headline } from "./model";
import { markSpot, pointOn, type Box } from "./sequence";
import { unseenSince } from "./sight";
import { EVENT_LOOK, LINE_LOOK, LINE_STAYS, OUTCOME_STAYS } from "./stages";
import { useLight } from "./steps";
import type { InboxItem, Run } from "./types";

/** `planner`: the brain at the start of a line that gives work, `step`: the latest one of its running turn. */
export interface Line { id: string; d: string; kind: "give" | "project" | "other"; agent: string; planner?: string; step?: string | null; state: LineState }

/** A handed-over task runs along the line of the planner that gave it; what comes back, along that of the batch's own planner. */
export function runsAlong(line: Line, { kind, agent, task, run }: Change): boolean {
  if (line.agent !== agent || EVENT_LOOK[kind].line !== line.kind) return false;
  const who = line.kind !== "give" ? undefined : kind === "handover" ? task?.dispatcher : run.owner_brain_id;
  return !who || who === line.planner;
}

/** The light on a line: once for a step the agent at work on it reports, or the planner that reviews what came along it. */
function Light({ line, on, agentOf }: { line: Line; on: boolean; agentOf: (task: string) => string | undefined }) {
  const n = useLight(on, line.kind === "project" ? (step) => agentOf(step.task) === line.agent : null, line.state.is === "reviewing" ? line.step : undefined);
  return n > 0 && <path key={n} className="light" d={line.d} pathLength={100} />;
}

const LIT: Flow[] = ["work", "merge", "reviewing"];
/** Where lines cross, the one that matters more is on top. */
const RANK: Flow[] = ["rest", "hold", "review", "reviewing", "work", "check", "merge", "bad", "you"];

/** `lit`: the lights run here, not in the conversation. */
export function Lines({ lines, cards, events, far, lit, runs }: { lines: Line[]; cards: Box[]; events: Change[]; far: number; lit: boolean; runs: Run[] }) {
  const agentOf = (id: string) => runs.flatMap((run) => run.tasks).find((task) => task.task_id === id)?.target_agent;
  // What just happened runs once along the line it belongs to; of several on one line the newest.
  const drawn = new Map<string, Change>();
  for (const event of events) for (const line of lines) if (runsAlong(line, event)) drawn.set(line.id, event);
  const taken = [...cards];
  const zoom = [1, 1.3, 1.9][far]!; // as --big in app.css
  const mark = (d: string, word: string) => {
    for (const label of far === 2 ? [""] : [word, ""]) {
      const wide = [...label].reduce<number>((n, c) => n + (c > "\u2e80" ? 12 : 6.5), 0);
      const size = { w: (22 + (label ? wide + 8 : 0)) * zoom, h: 22 * zoom };
      const at = markSpot(d, size, taken);
      if (!at) continue;
      taken.push({ x: at.x - size.w / 2, y: at.y - size.h / 2, ...size });
      return { ...at, label };
    }
    return null;
  };
  // Marks that ask for the operator find their place first.
  const order = [...lines].sort((a, b) => Number(b.state.is === "you") - Number(a.state.is === "you"));
  const marks = order.flatMap((line) => {
    const event = drawn.get(line.id);
    const look = event ? EVENT_LOOK[event.kind] : LINE_LOOK[line.state.is];
    if (!look.glyph) return [];
    const word = look.say() + (!event && line.state.n > 1 ? ` ${line.state.n}` : "");
    const at = mark(line.d, word);
    return at ? [{ ...at, key: event?.key ?? line.id, mood: look.mood, glyph: look.glyph, busy: !event && line.state.is === "check", fresh: Boolean(event) }] : [];
  });
  return <>
    <svg id="edges" aria-hidden="true">
      {[...lines].sort((a, b) => RANK.indexOf(a.state.is) - RANK.indexOf(b.state.is)).map((line) => {
        const { id, d, kind, state } = line;
        const tip = LIT.includes(state.is) ? pointOn(d, state.back ? 0.38 : 0.62) : null;
        return <g key={id} className={`${kind} is-${state.is} m-${LINE_LOOK[state.is].mood} ${state.back ? "back" : ""}`}>
          <path d={d} />
          {tip && <><Light line={line} on={lit} agentOf={agentOf} />
            <path className="way" d="M-4-4.5 2 0-4 4.5" transform={`translate(${tip.x} ${tip.y}) rotate(${tip.turn + (state.back ? 180 : 0)}) scale(${zoom})`} /></>}
        </g>;
      })}
      {[...drawn].map(([id, event]) => {
        const { mood, back, half } = EVENT_LOOK[event.kind];
        return <path key={event.key} className={`drawn m-${mood} ${back ? "back" : ""} ${half ? "half" : ""}`} pathLength={1} d={lines.find((l) => l.id === id)!.d} />;
      })}
    </svg>
    <div id="marks" aria-hidden="true">{marks.map((m) => <span key={m.key} className={`mk m-${m.mood} ${m.busy ? "busy" : ""} ${m.fresh ? "fresh" : ""}`} style={{ left: m.x, top: m.y }}>
      <Mark glyph={m.glyph} />{m.label && <b>{m.label}</b>}</span>)}</div>
  </>;
}

const SAID_EVERY = 4000;
/** One sentence for several things at once; a screen reader is told what ended and what waits, never every step. */
export function spoken(found: Change[], asked: InboxItem[]): string {
  const title = (c: Change) => c.task?.title ?? c.run.title;
  const one = (c: Change): string => {
    switch (c.kind) {
      case "merged": return T(`「${title(c)}」已合入`, `“${title(c)}” is merged`);
      case "kept": return T(`「${title(c)}」做完了`, `“${title(c)}” is done`);
      case "failed": return T(`「${title(c)}」没做成`, `“${title(c)}” failed`);
      case "retry": return T(`「${title(c)}」没通过检查，会再做一次`, `“${title(c)}” failed its checks and goes again`);
      case "batchDone": case "batchStopped": case "batchPaused": return EVENT_LOOK[c.kind].say();
      default: return "";
    }
  };
  // A failure the operator is asked about is told by the request.
  const told = found.filter((c) => !(c.kind === "failed" && asked.some((i) => i.task_id === c.task?.task_id)));
  // Of several things that happened to one task since the last sentence, the latest is said: "goes again" is stale once it failed.
  const latest = new Map<string, string>();
  for (const c of told) {
    const words = one(c), about = c.task?.task_id ?? `run ${c.run.run_id}`;
    if (words) { latest.delete(about); latest.set(about, words); }
  }
  const all = [...asked.map(headline), ...latest.values()];
  return all.slice(0, 3).join(T("。", ". ")) + (all.length > 3 ? T(`。还有 ${all.length - 3} 件`, `. ${all.length - 3} more`) : "");
}

/** What happened since the last reading, while it is news: `drawn` along the lines for a moment, `ended` a little longer on the
 *  cards, `said` for a screen reader. The first reading of a project, one after a gap, and what happened while the page was out of
 *  sight are taken as they are. `tick` counts the readings: one that brought nothing new is one all the same, and leaves no gap. */
export function useEvents(projectId: string | null, runs: Run[] | undefined, inbox: InboxItem[], tick: number): { drawn: Change[]; ended: Change[]; said: string } {
  const last = useRef<{ projectId: string; at: number; runs: Run[]; inbox: InboxItem[] } | null>(null);
  const [recent, setRecent] = useState<{ at: number; change: Change }[]>([]);
  const [said, setSaid] = useState({ text: "", at: 0 });
  const [toSay, setToSay] = useState<{ found: Change[]; asked: InboxItem[] }>({ found: [], asked: [] });
  useEffect(() => {
    if (!projectId || !runs) { last.current = null; return; } // nothing was read yet
    const at = Date.now();
    const was = last.current;
    last.current = { projectId, at, runs, inbox };
    if (was?.projectId !== projectId) { setRecent([]); return; }
    if (!inStep(was.at, at) || unseenSince(was.at)) return;
    const found = was.runs === runs ? [] : changes(was.runs, runs);
    const asked = newlyAsked(was.inbox, inbox);
    if (found.length) setRecent((old) => [...old.filter((r) => !found.some((c) => c.key === r.change.key)), ...found.map((change) => ({ at, change }))]);
    if (found.length || asked.length) setToSay((old) => ({ found: [...old.found, ...found], asked: [...old.asked, ...asked] }));
  }, [projectId, runs, inbox, tick]);

  const now = Date.now();
  useEffect(() => {
    const ends = recent.flatMap((r) => [r.at + LINE_STAYS, r.at + OUTCOME_STAYS]).filter((t) => t > now);
    if (!ends.length) { if (recent.length) setRecent([]); return; }
    const timer = setTimeout(() => setRecent((old) => [...old]), Math.min(...ends) - now + 10);
    return () => clearTimeout(timer);
  }, [recent]);

  useEffect(() => {
    const text = spoken(toSay.found, toSay.asked);
    if (!text) return;
    const timer = setTimeout(() => { setSaid({ text, at: Date.now() }); setToSay({ found: [], asked: [] }); }, Math.max(300, said.at + SAID_EVERY - Date.now()));
    return () => clearTimeout(timer);
  }, [toSay]);

  const within = (ms: number) => recent.filter((r) => now - r.at < ms).map((r) => r.change);
  return { drawn: within(LINE_STAYS), ended: within(OUTCOME_STAYS), said: said.text };
}
