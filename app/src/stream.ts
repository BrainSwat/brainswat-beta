// The Broker's events as they come, and how all windows of a browser share one stream of them. This runs in a worker as well,
// so nothing that belongs to a page is used here.

export interface Sent { id?: string; event?: string; data?: string }
export interface Listener {
  event: (sent: Sent, late: boolean) => void;
  /** `missed`: something may have happened that no event tells about. */ link: (up: boolean, missed: boolean) => void;
  /** The server no longer accepts this browser's sign-in. */ refused: () => void;
}

/** One parsed block of a `text/event-stream`: its fields, comments left out. */
export function parseEvent(block: string): Sent {
  const out: Record<string, string> = {};
  for (const line of block.split(/\r?\n/)) {
    const at = line.indexOf(":");
    if (at > 0) out[line.slice(0, at)] = line.slice(at + 1).trim();
  }
  return out;
}
export const isRefusal = (res: Response): boolean => res.status === 401 && Boolean(res.headers.get("WWW-Authenticate")?.includes("ma-studio"));

const CATCH_UP_MS = 1000;
const CATCH_UP_MOST = 200; // the server sends no more than this of what happened before; there may have been more
/** Every event after `after`, of one project or of all, until the returned function is called; `late` is what is sent right after
 *  connecting, which happened while nobody listened. Read with fetch, not EventSource: that delivers only event names listed
 *  beforehand, so a new kind of event would be missed silently. */
export function stream(projectId: string | null, after: number, on: Listener): () => void {
  const stop = new AbortController();
  let last = String(after);
  void (async () => {
    for (let missed = false; !stop.signal.aborted; missed = true) {
      try {
        const res = await fetch(`/api/live/events${projectId === null ? "" : `?project_id=${encodeURIComponent(projectId)}`}`, { signal: stop.signal, headers: { "Last-Event-ID": last } });
        if (isRefusal(res)) on.refused();
        if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
        on.link(true, missed);
        const linked = Date.now();
        const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
        let text = "", before = 0;
        for (let part = await reader.read(); !part.done; part = await reader.read()) {
          text += part.value;
          const blocks = text.split(/\r?\n\r?\n/);
          text = blocks.pop() ?? "";
          for (const sent of blocks.map(parseEvent)) {
            if (sent.id) last = sent.id;
            const late = Date.now() - linked < CATCH_UP_MS;
            if (sent.event) on.event(sent, late);
            if (late && ++before === CATCH_UP_MOST) on.link(true, true);
          }
        }
      } catch {
        if (stop.signal.aborted) return;
      }
      on.link(false, false);
      await new Promise((resolve) => setTimeout(resolve, 3000));
    }
  })();
  return () => stop.abort();
}

/** What a window tells the worker: the project it shows and the last event it knows of, "?" to hear whether the worker lives, null
 *  when it stops listening. The worker always answers. */
export type ToHub = { project: string; after: number } | "?" | null;
export interface FromHub { sent?: Sent; late?: boolean; up?: boolean; missed?: boolean; refused?: boolean }

/** The worker's side. A browser opens six connections to a server over HTTP/1.1, for all its windows together, and a stream keeps
 *  one for good: with one for each window the sixth window left none for anything else, and every window stood still. */
export function hub(open: typeof stream = stream): (port: Pick<MessagePort, "postMessage" | "onmessage">) => void {
  const windows = new Map<object, { project: string; after: number; tell: (message: FromHub) => void }>();
  const last = new Map<string, number>(); // the newest event of each project
  let from: number | null = null; // where the stream began; null before the first window
  let up: boolean | undefined;
  const on: Listener = {
    event: (sent, late) => {
      const { project_id: project, seq } = JSON.parse(sent.data ?? "{}") as { project_id?: string; seq?: number };
      if (project && seq) last.set(project, seq);
      for (const w of windows.values()) if (!project || project === "_global" || project === "_system" || project === w.project) w.tell({ sent, late });
    },
    link: (now, missed) => { up = now; for (const w of windows.values()) w.tell({ up, missed: missed || w.after < from! }); },
    refused: () => { for (const w of windows.values()) w.tell({ refused: true }); },
  };
  return (port) => {
    const tell = (message: FromHub) => port.postMessage(message);
    port.onmessage = ({ data }: MessageEvent<ToHub>) => {
      if (data === null) { windows.delete(port); return; }
      if (data === "?") { tell({}); return; }
      windows.set(port, { ...data, tell });
      // What happened between its own reading and now went to the other windows only.
      tell({ up, missed: up && (last.get(data.project) ?? 0) > data.after });
      if (from === null) { from = data.after; open(null, from, on); }
    };
  };
}
