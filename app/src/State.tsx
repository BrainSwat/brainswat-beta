// Where a task or a conversation stands, as one shape: the same in the sidebar, in the conversation and on the canvas.
export type Stand = "idle" | "wait" | "run" | "review" | "you" | "ok" | "bad" | "gone";

const ROUND = 2 * Math.PI * 6;
/** `at`: how many of the five steps are done; the ring of what is at work is drawn that far. `word`: for a screen reader where no text says it. */
export function State({ is, at = 2, size = 16, word }: { is: Stand; at?: number; size?: number; word?: string }) {
  return <svg className={`state ${is}`} width={size} height={size} viewBox="0 0 16 16" {...(word ? { role: "img", "aria-label": word } : { "aria-hidden": true })}>
    {is === "idle" && <circle cx="8" cy="8" r="2.5" className="solid" />}
    {is === "wait" && <circle cx="8" cy="8" r="6" strokeDasharray="2.1 2.612" />}
    {is === "run" && <><circle cx="8" cy="8" r="6" className="rest" /><circle cx="8" cy="8" r="6" className="arc" strokeDasharray={`${ROUND * Math.max(1, Math.min(4, at)) / 5} ${ROUND}`} /></>}
    {is === "review" && <><circle cx="8" cy="8" r="6" /><circle cx="8" cy="8" r="2.5" className="solid" /></>}
    {is === "you" && <><circle cx="8" cy="8" r="7.5" /><circle cx="8" cy="5.9" r="2.5" className="in" /><path d="M3.5 12.3c.6-2.3 2.3-3.3 4.5-3.3s3.900 1 4.500 3.300a6.200 6.200 0 0 1-9 0z" className="in" /></>}
    {is === "ok" && <><circle cx="8" cy="8" r="7" className="solid" /><path className="on" d="m5 8.300 2.100 2.100L11.200 6" /></>}
    {is === "bad" && <><circle cx="8" cy="8" r="7" className="solid" /><path className="on" d="m5.700 5.700 4.600 4.600M10.300 5.700l-4.600 4.600" /></>}
    {is === "gone" && <path d="M4 8h8" />}
  </svg>;
}
