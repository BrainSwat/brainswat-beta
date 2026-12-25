// What was read again and is the same keeps its old object, so that nothing that only depends on it is drawn or worked out again.
import { useCallback, useRef } from "react";

/** These grow all the time: signs of life of a computer or a planner, and the count of events. They alone are no change; where one
 *  is shown, as for a computer that went offline, something else changed too. */
const BEATS = new Set(["last_seen_at", "last_event_seq"]);

/** `next`, which nobody holds yet, with every part that is equal to the one in `old` replaced by that one; `old` itself when all of it is. */
export function keep<V>(old: unknown, next: V): V {
  if (Object.is(old, next) || typeof old !== "object" || typeof next !== "object" || !old || !next || Array.isArray(old) !== Array.isArray(next)) return next;
  const [was, now] = [old as Record<string, unknown>, next as Record<string, unknown>];
  const keys = Object.keys(now);
  let equal = keys.length === Object.keys(was).length;
  for (const key of keys) {
    now[key] = keep(was[key], now[key]);
    if (!Object.is(now[key], was[key]) && !(BEATS.has(key) && key in was)) equal = false;
  }
  return equal ? (old as V) : next;
}

/** The same function for as long as the component lives, doing what the newest one given does: for what is handed down to
 *  parts that are not drawn again. */
export function useSame<A extends unknown[], R>(run: (...given: A) => R): (...given: A) => R {
  const newest = useRef(run);
  newest.current = run;
  return useCallback((...given: A) => newest.current(...given), []);
}
