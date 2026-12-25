// Bringing the newest code of a project's own places to the agents. No React here.
import { api, operation, pause, q } from "./api";
import { T } from "./i18n";
import { broughtIn, list } from "./placeText";
import type { SyncedPlace } from "./types";

const DONE: Record<string, [string, string]> = {
  up_to_date: ["已经是最新的", "Already up to date"], fast_forward: ["已拿到最新代码", "The newest code is in"],
  merged: ["已合并最新代码", "The newest code is merged in"], conflict: ["有冲突，还没有合并", "There is a conflict; nothing was merged"],
};
export const syncUrl = (projectId: string) => `/api/live/projects/${q(projectId)}/sync`;

async function outcomeOf(projectId: string, started: Record<string, any>): Promise<Record<string, any>> {
  if (started.kind === "upstream") {
    for (;;) {
      const { job } = await api<{ job: { status: string; result: Record<string, any> | null } | null }>(`/api/live/projects/${q(projectId)}/upstream/job`);
      if (job?.status !== "running") return job?.result ?? {};
      await pause(1000);
    }
  }
  if (started.operation) {
    const result = await operation(started.operation.diag_id);
    return result.sync ?? { outcome: result.synced?.up_to_date ? "up_to_date" : "fast_forward" };
  }
  return started;
}

/** Brings it in and waits until that is over. `text` says how it ended; throws when nothing could be fetched. */
export async function fetchNewest(projectId: string): Promise<{ outcome: string; text: string }> {
  const url = syncUrl(projectId);
  let result = await outcomeOf(projectId, await api<Record<string, any>>(url, "POST"));
  const names = broughtIn((result.sources as SyncedPlace[]) ?? []);
  while (result.outcome === "verifying" || result.status === "VERIFYING") {
    await pause(1500);
    const record = await api<Record<string, any>>(`${url}/${q(result.sync_id)}`);
    result = record.status === "MERGED" ? { outcome: "merged" } : { ...record, sync_id: result.sync_id };
  }
  const outcome = result.outcome as string;
  const said = DONE[outcome];
  if (!said) throw new Error(result.message ?? result.reason ?? result.summary ?? T("没有拿到最新代码", "The newest code could not be fetched"));
  return { outcome, text: names.length && ["fast_forward", "merged"].includes(outcome) ? T(`${said[0]}：${list(names)}`, `${said[1]}: ${list(names)}`) : T(...said) };
}
