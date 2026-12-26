import { useCallback, useEffect, useState } from "react";
import { T, lang } from "./i18n";
import { isRefusal, stream, type FromHub, type Listener, type Sent, type ToHub } from "./stream";

export class ApiError extends Error {
  constructor(message: string, readonly status: number, readonly detail: unknown) {
    super(message);
  }
}

/** The last failures on this page, for a problem report; they stay in the page. */
export const recentErrors: string[] = [];
export function noteError(text: string): void {
  const line = `${new Date().toTimeString().slice(0, 8)} ${text.replace(/\s+/g, " ").slice(0, 300)}`;
  if (recentErrors.at(-1)?.slice(9) !== line.slice(9)) recentErrors.push(line);
  if (recentErrors.length > 12) recentErrors.shift();
}

/** Raised when the server no longer accepts this browser's sign-in; App shows the sign-in form. */
export const SIGNED_OUT = "bswat-signed-out";

const signedOut = () => void window.dispatchEvent(new Event(SIGNED_OUT));

export async function api<R>(path: string, method = "GET", body?: unknown, signal?: AbortSignal): Promise<R> {
  const res = await fetch(path, {
    method,
    signal,
    cache: "no-store",
    headers: { "X-BSwat-Lang": lang, ...(body === undefined ? {} : { "Content-Type": body instanceof Blob ? "application/octet-stream" : "application/json" }) },
    body: body === undefined || body instanceof Blob ? body : JSON.stringify(body),
  });
  if (isRefusal(res)) signedOut();
  const payload = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = payload.detail;
    const message = payload.error ?? (typeof detail === "string" ? detail : detail?.message) ?? `HTTP ${res.status}`;
    if (method !== "GET") noteError(`${method} ${path.split("?")[0]}: ${res.status} ${message}`);
    throw new ApiError(message, res.status, detail);
  }
  return payload as R;
}

export const q = encodeURIComponent;
export const pause = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** Read once when shown and again after each action; nothing without a path. */
export function useRead<R>(path: string | null) {
  const [data, setData] = useState<R | null>(null);
  const [error, setError] = useState("");
  const read = useCallback(async () => path === null ? undefined : api<R>(path).then((d) => { setData(d); setError(""); }, (err: Error) => setError(err.message)), [path, lang]);
  useEffect(() => { void read(); }, [read]);
  return { data, error, read };
}

/** Waits for something a Worker was asked to do; the Broker ends one that is never answered. A failure is thrown. */
export async function operation(diagId: string, onStatus: (status: string, sofar: Record<string, any> | null) => void = () => undefined): Promise<Record<string, any>> {
  for (;;) {
    const op = await api<{ status: string; result: Record<string, any> | null }>(`/api/live/diagnostics/${q(diagId)}`);
    if (op.status === "PASSED") return op.result ?? {};
    if (op.status === "FAILED") {
      const { refusal, summary, message, error, checks } = op.result ?? {};
      const failed = (checks as { status?: string; detail?: string }[] | undefined)?.find((c) => c.status === "FAIL")?.detail;
      throw new ApiError(refusal?.reason ?? message ?? error ?? summary ?? failed ?? T("那台电脑没有做成", "The computer could not do it"), 0, op.result);
    }
    onStatus(op.status, op.result);
    await pause(1000);
  }
}

const ANSWER_MS = 5000, QUIET_MS = 40_000; // the server says something every 15 seconds, and so does the worker when it cannot be reached
let shared: SharedWorker | null | undefined;
function sharedStream(): SharedWorker | null {
  if (shared === undefined) {
    try {
      shared = new SharedWorker(new URL("./eventsWorker.ts", import.meta.url), { type: "module", name: "bswat-events" });
      addEventListener("pagehide", (e) => { if (!e.persisted) shared?.port.postMessage(null satisfies ToHub); });
    } catch { shared = null; } // an old browser, or one on a phone
  }
  return shared;
}
/**
 * Calls `onEvent` for every Broker event of a project until the returned function is called; without one when something may have
 * happened that no event tells about. All windows of the browser listen to one stream (`stream.ts`); where a browser cannot
 * share one, or the worker that holds it does not answer, this window opens its own.
 */
export function followEvents(projectId: string, afterSeq: number, onEvent: (sent?: Sent, late?: boolean) => void, onLink: (up: boolean) => void): () => void {
  const on: Listener = {
    event: (sent, late) => { if (sent.event !== "ping") onEvent(sent, late); },
    link: (up, missed) => { onLink(up); if (missed) onEvent(); },
    refused: signedOut,
  };
  const worker = sharedStream();
  if (!worker) return stream(projectId, afterSeq, on);
  let stop = () => {};
  let timer: ReturnType<typeof setTimeout>;
  const say = (what: ToHub) => worker.port.postMessage(what);
  const leave = () => { clearTimeout(timer); say(null); worker.port.onmessage = null; worker.removeEventListener("error", alone); };
  const alone = () => { leave(); shared = null; stop = stream(projectId, afterSeq, on); onEvent(); };
  worker.port.onmessage = ({ data }: MessageEvent<FromHub>) => {
    clearTimeout(timer);
    timer = setTimeout(() => { say("?"); timer = setTimeout(alone, ANSWER_MS); }, QUIET_MS);
    if (data.refused) on.refused();
    if (data.sent) on.event(data.sent, Boolean(data.late));
    if (data.up !== undefined) on.link(data.up, Boolean(data.missed));
  };
  worker.addEventListener("error", alone); // it could not be loaded
  timer = setTimeout(alone, ANSWER_MS);
  stop = leave;
  say({ project: projectId, after: afterSeq });
  return () => stop();
}
