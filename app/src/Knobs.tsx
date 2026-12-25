// What is set most often about an agent, on its card: whether it plans, what it may do, its model and how hard it thinks.
import { useState, useSyncExternalStore } from "react";
import type { Desk } from "./Actions";
import { RoleMarks } from "./Agent";
import { paysByUse } from "./balance";
import { ModelSetting } from "./AgentMore";
import { Opens, Switch } from "./controls";
import { Dial, type Stop } from "./Dial";
import { api, q } from "./api";
import { T } from "./i18n";
import { cannotPlan, elsewhere, modelName, plansNow } from "./model";
import { CeilingDial, CeilingMark, levelOnCard } from "./Permission";
import { levelName } from "./permissionText";
import { useReadings } from "./readings";
import type { Entity, Worker } from "./types";
import { useAct, useSay } from "./ui";

const EFFORTS: Record<string, [string, string]> = {
  off: ["不思考", "Off"], disabled: ["不思考", "Off"], minimal: ["最低", "Minimal"], low: ["低", "Low"], medium: ["中", "Medium"], high: ["高", "High"], xhigh: ["很高", "Very high"], max: ["最高", "Maximum"], ultra: ["极限", "Ultra"],
};
const EFFORT_SAYS: Record<string, [string, string]> = {
  off: ["直接写，最快最省。只适合一眼看得出的小改动。", "Writes at once; fastest and cheapest. Only for changes that are obvious."],
  minimal: ["几乎不想就动手，适合改字、改名。", "Hardly thinks first; for wording and renames."],
  low: ["想一下就动手，快也省。适合范围清楚的小任务。", "Thinks briefly; quick and cheap. For small tasks with a clear scope."],
  medium: ["一般任务够用，快慢和质量居中。", "Enough for ordinary tasks; in the middle for speed and care."],
  high: ["想得更细，适合改几处互相关联的代码。", "Thinks more; for changes that touch code in several places."],
  xhigh: ["很仔细，适合难查的问题和大改动。明显更慢。", "Very careful; for hard problems and large changes. Clearly slower."],
  max: ["能想多细想多细，最慢，最费额度。", "As careful as it can be; slowest, and uses the most quota."],
  ultra: ["比最高还多，可能要很久。留给别的办法都不行的时候。", "Beyond the maximum and possibly very long. For when nothing else worked."],
};
EFFORT_SAYS.disabled = EFFORT_SAYS.off!;
/** The kinds of agent that can plan, with the efforts each takes when it does not say so itself. */
export const EFFORTS_OF: Record<string, string[]> = {
  claude_code: ["low", "medium", "high", "xhigh", "max"], agy: ["low", "medium", "high", "xhigh", "max"], codex: ["low", "medium", "high", "xhigh", "max", "ultra"],
  dsh: [], // it says itself which levels its model has
};
export const effortName = (effort: string): string => (EFFORTS[effort] ? T(...EFFORTS[effort]!) : effort);
export function effortStops(worker: Worker | undefined, type: string, now: string): Stop[] {
  const levels = [...new Set([...(worker?.effort_levels ?? EFFORTS_OF[type] ?? []), ...(now ? [now] : [])])];
  return levels.map((l) => ({ value: l, name: effortName(l), hint: EFFORT_SAYS[l] ? T(...EFFORT_SAYS[l]!) : undefined }));
}

/** The machine that runs an agent, and how the agent is set up there. */
export function configOf(id: string, worker: Worker | undefined, desk: Desk) {
  const node = desk.ws.nodes.find((n) => n.node_id === worker?.node_id) ?? desk.ws.nodes.find((n) => n.configured_executors.some((x) => x.agent_id === id));
  return { node, config: node?.configured_executors.find((x) => x.agent_id === id) };
}

/** The agents being connected as planners right now: the card shows it, whichever box started it and whether that is still open. */
let connections: string[] = [];
const watchers = new Set<() => void>();
const setConnections = (now: string[]) => { connections = now; watchers.forEach((tell) => tell()); };
export async function connecting(id: string, work: () => Promise<void>): Promise<void> {
  setConnections([...connections, id]);
  try { await work(); } finally { setConnections(connections.filter((x) => x !== id)); }
}
export const useConnections = (): string[] => useSyncExternalStore((tell) => { watchers.add(tell); return () => watchers.delete(tell); }, () => connections);
export const useConnecting = (id: string): boolean => useConnections().includes(id);

/** Whether an agent plans: the switch, in its card's box and in its settings. */
export function Plans({ entity, desk }: { entity: Entity; desk: Desk }) {
  const say = useSay();
  const [error, setError] = useState("");
  const wait = useConnecting(entity.id);
  const plans = plansNow(entity, desk.ws.brains);
  const others = desk.entities.filter((e) => e.id !== entity.id && plansNow(e, desk.ws.brains));
  const only = plans && !others.length;
  const id = entity.agent_id ?? entity.id;
  const worker = desk.ws.snap.workers.find((w) => w.agent_id === id);
  const { node } = configOf(id, worker, desk);
  const far = elsewhere(node?.node_id, desk.ws.nodes);
  const no = cannotPlan(worker, plans);
  const flip = () => connecting(entity.id, async () => {
    setError("");
    try {
      await api(`/api/live/projects/${q(desk.projectId)}/planner`, "PUT", { agent_id: entity.id, plans: !plans });
      await desk.refresh();
      say(plans ? T(`${entity.name} 不再规划`, `${entity.name} no longer plans`) : T(`${entity.name} 可以规划了，在对话框里选它`, `${entity.name} can plan now: choose it in the chat`));
    } catch (err) { setError((err as Error).message); await desk.refresh(); }
  });
  return <><Switch label={T("也当规划者", "Orchestrates too")} on={plans} busy={wait} disabled={only || Boolean(no)} onPick={() => void flip()} hint={no ? no : wait ? plans ? T("正在交接…", "Handing over…") : T("正在接通…", "Connecting…") : T("拆任务、分活、审查。可以有好几个。", "Splits the work, hands it out and reviews. There can be several.") + (far ? T(`它在 ${far} 上，那台电脑要开着。`, ` It is on ${far}, which has to stay on.`) : "")} />
    {only && <p className="h">{T("它是唯一的规划者。先打开另一个，才能关掉它。", "It is the only one. Switch another on first.")}</p>}
    {error && <p className="err" role="alert">{error}</p>}</>;
}

export function ModelBox({ entity, worker, desk }: { entity: Entity; worker?: Worker; desk: Desk }) {
  const id = entity.agent_id ?? entity.id;
  const { node, config } = configOf(id, worker, desk);
  const readings = useReadings(worker, true, desk);
  const { busy, act } = useAct();
  if (!config) return <p className="h">{T("这个 Agent 的模型在它所在的电脑上设置。", "This agent's model is set on its own computer.")}</p>;
  const change = (patch: Record<string, unknown>) => act(async () => { await api(`/api/live/nodes/${q(node!.node_id)}/executors`, "POST", { ...config, ...patch }); await desk.refresh(); });
  const effort = config.reasoning_effort ?? "";
  const stops = effortStops(worker, worker?.executor_type ?? config.executor_type, effort);
  return <div aria-busy={busy}>
    <ModelSetting model={config.model_hint ?? ""} worker={worker} readings={readings} onSave={(model) => void change({ model_hint: model })} />
    {stops.length > 0 && <Dial label={T("思考强度", "Effort")} stops={stops} value={effort} onPick={(v) => change({ reasoning_effort: v })}
      rest={{ value: "", name: T("默认", "Default"), hint: T("用这个工具自己的强度。点或拖到一档就改用那一档。", "The tool's own effort. Click or drag to a stop to use that one.") }} />}
    <p className="h">{worker && paysByUse(worker) ? T("越往右越仔细，也越花钱、越慢。", "Further right is more careful, costs more and takes longer. ") : T("越往右越仔细，也越费额度和时间。", "Further right is more careful and uses more quota and time. ")}{T("对用到它的所有项目生效。", "Applies to every project that uses it.")}</p>
  </div>;
}

/** How hard it thinks, as bars: seen at a glance, also where the model's name is cut off. */
function Bars({ stops, value }: { stops: Stop[]; value: string }) {
  const at = stops.findIndex((x) => x.value === value);
  if (at < 0) return null;
  const full = Math.max(1, Math.round(((at + 1) / stops.length) * 4));
  return <svg className="bars" viewBox="0 0 14 12" aria-hidden="true">{[3, 5.500, 8, 11].map((h, i) => <rect key={h} x={i * 3.700} y={12 - h} width="2.500" height={h} rx="1" className={i < full ? "on" : ""} />)}</svg>;
}

/** The three buttons under an agent's name, on the canvas and at the head of its panel. */
export function Knobs({ entity, worker, desk }: { entity: Entity; worker?: Worker; desk: Desk }) {
  const plans = plansNow(entity, desk.ws.brains);
  const wait = useConnecting(entity.id);
  const may = levelOnCard(entity, worker, desk);
  const { node, config } = configOf(entity.agent_id ?? entity.id, worker, desk);
  const canPlan = plans || !worker || worker.executor_type in EFFORTS_OF || Boolean(elsewhere(node?.node_id, desk.ws.nodes)); // says why not
  const model = config?.model_hint || worker?.model_hint; // what was chosen; its computer reports it a little later
  const effort = config?.reasoning_effort ?? "";
  const stops = effortStops(worker, worker?.executor_type ?? config?.executor_type ?? "", effort);
  const face = [model ? modelName(model) : T("默认模型", "Default model"), effort && effortName(effort)].filter(Boolean).join(" · ");
  return <div className="knobs">
    {canPlan ? <Opens className={`does ${wait ? "wait" : ""}`} label={T("身份", "Role")} title={plans ? T("规划，也执行", "Plans and works") : T("只执行", "Works only")} face={<RoleMarks plans={plans} />}>{() => <><h3>{T("身份", "Role")}</h3><Plans entity={entity} desk={desk} /><Switch label={T("执行", "Works on tasks")} on disabled onPick={() => undefined} hint={T("改代码。每个 Agent 都能做。", "Changes the code. Every agent does.")} /></>}</Opens>
      : <span className="opens does fixed"><RoleMarks plans={false} /></span>}
    {may && <Opens className="may" label={T("权限", "Permission")} title={levelName(may)} face={<CeilingMark level={may} />}>{() => <CeilingDial agent={entity} desk={desk} />}</Opens>}
    {(worker || config) && <Opens className="brainpower" label={T("模型和思考强度", "Model and effort")} title={face} face={<><Bars stops={stops} value={effort} /><span>{model ? modelName(model) : T("默认模型", "Default model")}</span></>}>{() => <ModelBox entity={entity} worker={worker} desk={desk} />}</Opens>}
  </div>;
}
