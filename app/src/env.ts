// What the page says about an environment (a server, a container, WSL, a computer) and what it saves of one. No React.
import { T, clock } from "./i18n";
import type { Line } from "./model";
import type { Entity, EnvHold, MachineNode, Snapshot, StudioState } from "./types";

type Nodes = Pick<MachineNode, "node_id" | "is_embedded" | "tailnet">[];
type Status = NonNullable<Entity["status"]>;

/* ---------------- which computer runs its commands ---------------- */

const embedded = (nodes: Nodes) => nodes.find((n) => n.is_embedded)?.node_id;
/** "This computer" is stored in three ways: as nothing, under its old name, and by its own ID. */
export const isHere = (id: string | undefined, nodes: Nodes): boolean => !id || id === "broker-local" || id === embedded(nodes);
/** The choices besides "this computer". A computer that is gone stays one while the environment is bound to it. */
export function runners(bound: string | undefined, nodes: Nodes): { id: string; gone: boolean }[] {
  const others = nodes.filter((n) => !n.is_embedded).map((n) => ({ id: n.node_id, gone: false }));
  return isHere(bound, nodes) || others.some((o) => o.id === bound) ? others : [...others, { id: bound!, gone: true }];
}
/** The computer an agent runs on, where that one was joined over Tailscale and does not run the commands of this environment
 *  itself: only the server could pass them on, and it does not do so for a joined computer. */
export function cutOff(agentNode: string | undefined, env: Entity, nodes: Nodes): string | null {
  const node = nodes.find((n) => n.node_id === agentNode);
  return node?.tailnet && env.worker_node_id !== node.node_id ? node.node_id : null;
}

/* ---------------- what it is ---------------- */

export const TYPES: [string, string, string][] = [["ssh", "服务器（SSH）", "Server (SSH)"], ["docker", "Docker 容器", "Docker container"], ["wsl", "WSL", "WSL"]];
/** One of the types that can be chosen here; the others come from the older page and stay what they are. */
export const isChoice = (type: string): boolean => TYPES.some(([t]) => t === type);
export function envKind(env: Pick<Entity, "env_type" | "worker_node_id">, nodes: Nodes): string {
  switch (env.env_type ?? "ssh") {
    case "ssh": return "SSH";
    case "docker": return "Docker";
    case "wsl": return "WSL";
    case "local": return isHere(env.worker_node_id, nodes) ? T("这台电脑", "This computer") : T(`电脑 ${env.worker_node_id}`, `Computer ${env.worker_node_id}`);
    case "tailscale": return "Tailscale";
    case "k8s": return "Kubernetes";
    case "cloud_sandbox": return T("云端沙箱", "Cloud sandbox");
    default: return env.env_type!;
  }
}
export const envWhere = (env: Entity, nodes: Nodes): string => [envKind(env, nodes), env.env_type !== "local" && env.host].filter(Boolean).join(" · ");

/* ---------------- can it be used ---------------- */

/** `ssh_auth_ok` is only false where the computer answered, so it goes before what `state` says. */
export function envState(st: Status | undefined): Line {
  const why = (st?.detail ?? "").replace(/^\[via [^\]]*\]\s*/, "");
  if (!st?.last_probed_at) return { tone: "idle", text: T("还没有检查过", "Not checked yet") };
  if (st.ssh_auth_ok === false) return { tone: "wait", text: T("有回应，但登录不了", "Answers, but login fails"), why: why.split("⚠️").at(-1)!.trim() };
  if (st.state === "FAULT") return { tone: "wait", text: T("连不上", "Cannot be reached"), why };
  return { tone: "ok", text: T("能连上", "Reachable") };
}

export interface Checked { probe: { ok: boolean; detail?: string; last_probed_at?: string }; state?: Pick<StudioState, "inventory"> }
/** What a check found, or `null` when nothing answered in time: then the server left the stored state as it was. */
export function found(id: string, { probe, state }: Checked): Line | null {
  const status = state?.inventory.envs?.find((e) => e.id === id)?.status;
  return status?.last_probed_at && (probe.ok || status.last_probed_at === probe.last_probed_at) ? envState(status) : null;
}

/* ---------------- who uses it now ---------------- */

export const envUse = (id: string, locks: Snapshot["env_locks"]): { holders: EnvHold[]; waiting: EnvHold[]; alone: boolean } => {
  const { holders = [], waiting = [] } = locks?.[id] ?? {};
  return { holders, waiting, alone: holders.some((h) => h.mode === "exclusive") };
};
/** One line for the card; `null` while nobody uses it. */
export function inUse(id: string, locks: Snapshot["env_locks"], name: (agent: string | undefined) => string): Line | null {
  const { holders, waiting, alone } = envUse(id, locks);
  const n = waiting.length;
  if (!holders.length) return n ? { tone: "idle", text: T(`${n} 个在等`, `${n} waiting`) } : null;
  const names = [...new Set(holders.map((h) => name(h.agent_id)))];
  const who = names.length === 1 ? names[0]! : T(`${names.length} 个 Agent`, `${names.length} agents`);
  const says = alone ? T(`${who} 独占`, `${who} alone`) : T(`${who} 在用`, names.length === 1 ? `${who} uses it` : `${who} use it`);
  return { tone: "run", text: n ? T(`${says}，${n} 个在等`, `${says}, ${n} waiting`) : says };
}
/** Since when a command runs or waits, and whether it is, or has to be, the only one. */
export function holdText(hold: EnvHold, waits: boolean): string {
  const at = hold.since ? clock(new Date(hold.since * 1000).toISOString()) : "";
  const alone = hold.mode === "exclusive";
  return [at && (waits ? T(`${at} 起在等`, `waiting since ${at}`) : T(`${at} 开始`, `since ${at}`)),
    alone && (waits ? T("要等别的都结束，单独运行", "runs alone, once all others have ended") : T("独占，别的都要等它结束", "alone: all others wait for it to end"))].filter(Boolean).join(T("，", ", "));
}

/* ---------------- its settings ---------------- */

export interface EnvForm { name: string; env_type: string; host: string; port: string; credential_ref: string; work_dir: string; worker_node_id: string; exclusive_only: boolean }
export const formOf = (env: Partial<Entity>): EnvForm => ({
  name: env.name ?? "", env_type: env.env_type ?? "ssh", host: env.host ?? "", port: env.port ? String(env.port) : "", credential_ref: env.credential_ref ?? "",
  work_dir: env.work_dir ?? "", worker_node_id: env.worker_node_id ?? "", exclusive_only: Boolean(env.exclusive_only),
});
export const toEnv = (f: EnvForm) => {
  const [name, host, credential_ref] = [f.name.trim(), f.host.trim(), f.credential_ref.trim()];
  return { name: name || host || credential_ref || (f.env_type === "wsl" ? "WSL" : f.env_type), env_type: f.env_type, host, port: f.port ? Number(f.port) : null, credential_ref,
    work_dir: f.work_dir.trim(), worker_node_id: f.worker_node_id, exclusive_only: f.exclusive_only };
};
/** Only what was changed in the form: everything else stays as it is stored, also what the form does not show. */
export function changed(start: EnvForm, now: EnvForm): Partial<ReturnType<typeof toEnv>> {
  const before = toEnv(start);
  return Object.fromEntries(Object.entries(toEnv(now)).filter(([key, value]) => value !== before[key as keyof typeof before]));
}
/** What decides where a check goes and as whom. */
export const REACHES = ["env_type", "host", "port", "credential_ref", "worker_node_id"] as const;
/** An address is asked for where a new one needs it; one from the older page can be saved as it is. */
export const isComplete = (f: EnvForm): boolean => !isChoice(f.env_type) || f.env_type === "wsl" || Boolean(f.host.trim() || f.credential_ref.trim());
