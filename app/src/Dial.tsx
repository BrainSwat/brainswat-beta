// A choice between ordered levels: a track with a stop for each. Pointing at a stop says what it means, a click or a drag picks it.
import { useRef, useState, type ReactNode } from "react";
import { Segments } from "./controls";
import { T } from "./i18n";

/** `no`: why it cannot be picked. `warn`: a level to think twice about. */
export interface Stop<V extends string = string> { value: V; name: string; hint?: ReactNode; no?: string; warn?: boolean }

/** The stop nearest to where the pointer is on a track of `count` stops. */
export const nearest = (x: number, left: number, width: number, count: number): number =>
  count < 2 || width <= 0 ? 0 : Math.max(0, Math.min(count - 1, Math.round(((x - left) / width) * (count - 1))));

/** The next stop that can be picked, going from `at` in steps of `by`; `at` itself when there is none. */
export function next(stops: Stop[], at: number, by: 1 | -1): number {
  for (let i = at + by; i >= 0 && i < stops.length; i += by) if (!stops[i]!.no) return i;
  return at;
}

/** What was picked stands while it is being saved; it goes back only when saving failed. */
function useKept<V extends string>(value: V, onPick: (value: V) => unknown): [V, (to: V) => Promise<void>] {
  const [put, setPut] = useState<V | null>(null);
  const wanted = useRef<V | null>(null);
  const saving = useRef(false);
  const set = async (to: V) => {
    setPut(to); wanted.current = to;
    if (saving.current) return; // the last one wins, once the one on its way is through
    saving.current = true;
    try { while (wanted.current !== null) { const next = wanted.current; wanted.current = null; await onPick(next); } } finally { saving.current = false; setPut(null); }
  };
  return [put ?? value, set];
}

/** `rest`: the value for "nothing chosen", which is no level of its own, and its name; the track has no knob then. */
export function Dial<V extends string>({ label, stops, value, onPick, busy, rest }: {
  label: string; stops: Stop<V>[]; value: V; onPick: (value: V) => unknown; busy?: boolean; rest?: Stop<V>;
}) {
  const track = useRef<HTMLDivElement>(null);
  const [over, setOver] = useState<number | null>(null);
  const [held, setHeld] = useState(false);
  const [shown, set] = useKept(value, onPick);
  const now = stops.findIndex((s) => s.value === shown);
  const at = held && over !== null && !stops[over]!.no ? over : now;
  const told = stops[over ?? now] ?? rest;
  const pick = (i: number) => { const stop = stops[i]; if (stop && !stop.no && !busy && stop.value !== shown) void set(stop.value); };
  const where = (e: React.PointerEvent) => { const box = track.current!.getBoundingClientRect(); return nearest(e.clientX, box.left, box.width, stops.length); };
  return (
    <div className={`dial ${at < 0 ? "unset" : stops[at]!.warn ? "warn" : ""}`}>
      <div className="dialhead"><b>{label}</b><span>{(stops[at] ?? rest)?.name}</span></div>
      <div className="dialtrack" ref={track} role="radiogroup" aria-label={label} aria-busy={busy} style={{ "--n": Math.max(1, stops.length - 1), "--at": Math.max(0, at) } as React.CSSProperties}
        onPointerDown={(e) => { e.preventDefault(); e.stopPropagation(); track.current!.setPointerCapture(e.pointerId); setHeld(true); setOver(where(e)); }}
        onPointerMove={(e) => setOver(where(e))}
        onPointerUp={(e) => { if (held) pick(where(e)); setHeld(false); if (e.pointerType !== "mouse") setOver(null); }}
        onPointerCancel={() => { setHeld(false); setOver(null); }} onPointerLeave={() => { if (!held) setOver(null); }}>
        <span className="dialfill" />
        {stops.map((stop, i) => <button key={stop.value} type="button" role="radio" aria-checked={i === now} aria-label={[stop.name, stop.no].filter(Boolean).join(T("，", ", "))} aria-disabled={Boolean(stop.no)}
          tabIndex={i === Math.max(0, now) ? 0 : -1} className={`${i <= at ? "in" : ""} ${stop.no ? "no" : ""} ${over === i ? "over" : ""}`} style={{ "--i": i } as React.CSSProperties}
          onFocus={(e) => { if (e.currentTarget.matches(":focus-visible")) setOver(i); }} onBlur={() => setOver(null)}
          onKeyDown={(e) => {
            const by = e.key === "ArrowRight" || e.key === "ArrowUp" ? 1 : e.key === "ArrowLeft" || e.key === "ArrowDown" ? -1 : 0;
            if (!by) return;
            e.preventDefault(); e.stopPropagation();
            const to = next(stops, i, by);
            (track.current!.querySelectorAll("button")[to] as HTMLElement).focus();
            pick(to);
          }} />)}
        <i className="dialknob" />
      </div>
      <div className="dialends" aria-hidden="true"><span>{stops[0]?.name}</span><span>{stops.at(-1)?.name}</span></div>
      <p className={`dialsays ${over !== null ? "on" : ""}`} aria-live="off">{told && <><b>{told.name}</b>{told.no ?? told.hint}</>}</p>
      {rest && now >= 0 && <button type="button" className="link dialrest" disabled={busy} onClick={() => void set(rest.value)}>{T(`恢复${rest.name}`, `Back to ${rest.name.toLowerCase()}`)}</button>}
    </div>
  );
}

/** A choice between a few things that are named rather than measured: all of them in sight, side by side. The line below says what
 *  the one pointed at means, or the one that is chosen; it keeps the room of the longest, so nothing moves. */
export function Choice<V extends string>({ label, stops, value, onPick }: { label: string; stops: Stop<V>[]; value: V; onPick: (value: V) => unknown }) {
  const [over, setOver] = useState<V | null>(null);
  const [now, set] = useKept(value, onPick);
  return <div className="choice"><div className="setrow still few"><span>{label}</span><Segments label={label} value={now} onPick={(v) => void set(v)} onPoint={setOver} options={stops} /></div>
    <div className="says">{stops.map((s) => <p key={s.value} className={s.value === (over ?? now) ? "on" : ""}>{s.hint}</p>)}</div></div>;
}
