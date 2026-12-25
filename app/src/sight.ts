// A page nobody sees need not read anything: it catches up at once when it comes back into sight.

let turned = -Infinity; // when it last went out of sight or came back
export const followSight = (): void => document.addEventListener("visibilitychange", () => { turned = Date.now(); });
/** Whether the page was out of sight at any moment since then. */
export const unseenSince = (at: number): boolean => document.hidden || turned > at;

/** Calls `read` every `ms` while the page is in sight, and when it comes back, until the returned function is called. */
export function whileSeen(read: () => void, ms: number): () => void {
  const now = () => { if (!document.hidden) read(); };
  const timer = setInterval(now, ms);
  document.addEventListener("visibilitychange", now);
  return () => { clearInterval(timer); document.removeEventListener("visibilitychange", now); };
}
