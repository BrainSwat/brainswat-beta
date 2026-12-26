// Reading an agent's quota or balance and its models again. Each asks its command-line tool on its own computer: that starts a process
// and takes up to a minute, but no model is called and no quota is used.
import { useEffect, useRef, useSyncExternalStore } from "react";
import type { Desk } from "./Actions";
import { ApiError, api, q } from "./api";
import { paysByUse } from "./balance";
import { PHONE } from "./frame";
import { T, clock } from "./i18n";
import type { MachineNode, Worker } from "./types";
import { useSay } from "./ui";

export type Reading = "account" | "models";
const AGAIN_MS = 5 * 60_000; // opening a panel does not ask the same agent more often than this
const FRESH_MS = 60_000; // its computer reads the quota every few minutes by itself; a reading this new is not repeated

// Outside React: a panel that is closed and opened again finds what still runs, and does not start it twice.
let running: readonly string[] = [];
const startedAt = new Map<string, number>();
const watchers = new Set<() => void>();
const setRunning = (next: readonly string[]) => { running = next; watchers.forEach((tell) => tell()); };
const watch = (tell: () => void) => { watchers.add(tell); return () => { watchers.delete(tell); }; };

/** What can be read on demand: only some tools tell their quota without doing a task. */
export function readable(worker: Worker | undefined, nodes: MachineNode[]): Reading[] {
  if (PHONE || !worker || worker.node_status !== "ONLINE" || worker.executor_type === "mock") return [];
  const told = nodes.find((n) => n.node_id === worker.node_id)?.executors.find((x) => x.agent_id === worker.agent_id);
  return told?.quota_refresh_supported ? ["account", "models"] : ["models"];
}

/** Whether opening the panel reads it: not while the agent works, and not when it was read a moment ago. */
export function due(what: Reading, worker: Worker, last: number | undefined, now: number): boolean {
  const checked = what === "account" ? Date.parse(worker.account?.checked_at ?? "") || 0 : 0;
  return !worker.current_load && now - (last ?? 0) >= AGAIN_MS && now - checked >= FRESH_MS;
}

export function failure(what: Reading, err: unknown): string {
  const status = err instanceof ApiError ? err.status : 0;
  if (status === 429) return T("刚刚读过，半分钟后再试", "Read a moment ago; try again in half a minute");
  if (status === 409) return T("它所在的电脑不在线", "Its computer is offline");
  if (status === 504) return T("它所在的电脑没有及时回答", "Its computer did not answer in time");
  return (what === "account" ? T("没有读到：", "Could not read it: ") : T("没能读到模型列表：", "Could not read the models: ")) + (err as Error).message;
}

async function read(what: Reading, worker: Worker): Promise<string> {
  const url = `/api/live/agents/${q(worker.agent_id)}/refresh-${what}`;
  if (what === "account") {
    const { account } = await api<{ account: Worker["account"] }>(url, "POST");
    if (account?.balance) {
      return Date.now() - Date.parse(account.balance.read_at) < FRESH_MS ? T("余额已更新", "Balance updated")
        : T(`这次没有读到余额，显示的还是 ${clock(account.balance.read_at)} 的`, `The balance could not be read now; this is still the one of ${clock(account.balance.read_at)}`);
    }
    if (paysByUse(worker)) return T("没有读到余额", "No balance could be read");
    return account?.windows?.length ? T("额度已更新", "Quota updated") : T("读过了，它没有给出额度", "Read, but it reports no quota");
  }
  const found = await api<{ available_models: string[]; models_detail?: string }>(url, "POST");
  if (found.models_detail) return T(`没能读到模型列表：${found.models_detail}`, `Could not read the models: ${found.models_detail}`);
  const n = found.available_models.length;
  return n ? T(`读到 ${n} 个模型`, `Found ${n} ${n === 1 ? "model" : "models"}`) : T("它没有给出模型列表", "It gave no list of models");
}

export interface Readings { can: Reading[]; busy: (what: Reading) => boolean; again: (what: Reading) => void }

export function useReadings(worker: Worker | undefined, open: boolean, desk: Desk): Readings {
  const say = useSay();
  const now = useSyncExternalStore(watch, () => running);
  const refresh = useRef<Desk["refresh"] | null>(null);
  // The answer may come after another project was opened: then this one is not drawn again.
  useEffect(() => { refresh.current = desk.refresh; return () => { refresh.current = null; }; }, [desk.refresh]);
  const can = readable(worker, desk.ws.nodes);
  const start = async (what: Reading, tell: (text: string) => void) => {
    const key = `${what} ${worker!.agent_id}`;
    if (running.includes(key)) return;
    startedAt.set(key, Date.now());
    setRunning([...running, key]);
    try {
      const text = await read(what, worker!);
      await refresh.current?.();
      tell(text);
    } catch (err) {
      tell(failure(what, err));
    } finally {
      setRunning(running.filter((k) => k !== key));
    }
  };
  const id = worker?.agent_id;
  useEffect(() => {
    if (open && worker) for (const what of can) if (due(what, worker, startedAt.get(`${what} ${id}`), Date.now())) void start(what, () => undefined);
  }, [open, id, can.join()]);
  return { can, busy: (what) => now.includes(`${what} ${id}`), again: (what) => void start(what, say) };
}
