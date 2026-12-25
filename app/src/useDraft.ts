import { useSyncExternalStore } from "react";
import { draftAt, move, pack, sent, unpack, write, type Drafts } from "./drafts";

// Kept per window (sessionStorage), as its tabs are: two windows do not write over each other's.
const KEY = "bswat-drafts";
let all: Drafts = (() => { try { return unpack(sessionStorage.getItem(KEY)); } catch { return []; } })();
const watchers = new Set<() => void>();
function set(next: Drafts): void {
  if (next === all) return;
  all = next;
  try { sessionStorage.setItem(KEY, pack(all)); } catch { /* full, or not allowed: it is there until the page is loaded again */ }
  watchers.forEach((tell) => tell());
}
// A window opened from this one starts with a copy of what is kept here: what one of them has sent is gone in both.
let windows: BroadcastChannel | undefined;
function watch(tell: () => void) {
  if (!windows && typeof BroadcastChannel !== "undefined") {
    windows = new BroadcastChannel(KEY);
    windows.onmessage = ({ data }: MessageEvent<{ place: string; text: string }>) => set(sent(all, data.place, data.text));
  }
  watchers.add(tell);
  return () => void watchers.delete(tell);
}

/** What stands in the box of this place. It is looked up by the place in the same drawing, so no box ever shows another one's. */
export const useDraft = (place: string): string => useSyncExternalStore(watch, () => draftAt(all, place));
export const setDraft = (place: string, text: string | ((now: string) => string)): void => set(write(all, place, typeof text === "string" ? text : text(draftAt(all, place))));
export const hasDraft = (place: string): boolean => draftAt(all, place).trim() !== "";
export const moveDraft = (from: string, to: string): void => set(move(all, from, to));
export function draftSent(place: string, text: string): void {
  set(sent(all, place, text));
  windows?.postMessage({ place, text });
}

// On its way from this place. The box may be left and come back to before the answer is there, and must not send the same again.
let going: readonly string[] = [];
export const useSending = (place: string): boolean => useSyncExternalStore(watch, () => going.includes(place));
export async function sending<R>(place: string, work: () => Promise<R>): Promise<R> {
  const tell = (now: readonly string[]) => { going = now; watchers.forEach((w) => w()); };
  tell([...going, place]);
  try { return await work(); } finally { tell(going.filter((p) => p !== place)); }
}
