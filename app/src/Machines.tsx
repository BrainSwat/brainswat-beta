import { useEffect } from "react";
import { whileSeen } from "./sight";
import { useTailnet } from "./Tailnet";
import { AddComputer } from "./More";
import { NetworkCheck } from "./Network";
import { Offers } from "./Start";
import { api, operation, q, useRead } from "./api";
import { PHONE } from "./frame";
import { T, clock } from "./i18n";
import { cliOf } from "./signIn";
import { MANAGED, ToolLine } from "./Tools";
import type { MachineNode, Snapshot } from "./types";
import { Dialog, useAct, useSay } from "./ui";
import { sure } from "./controls";

/** What the Broker says an upgrade is waiting for, in the reader's language. */
const WHY: Record<string, [string, string]> = {
  "Worker node is offline": ["离线，连上后才能升级", "Offline; it can be upgraded once it is back"],
  "Worker has an active lease. Wait until idle.": ["有任务在跑，做完再升级", "A task is running; upgrade it afterwards"],
  "Worker is too old to upgrade itself. Install the new version by hand once.": ["版本太旧，要在那台电脑上手动装一次新版", "Too old to upgrade from here; install the new version there once"],
  "Broker releases directory is missing": ["这台电脑上没有可以分发的安装包", "There is no package on this computer to hand out"],
};
/** `joined`: it came over Tailscale. It has a BrainSwat of its own, which nobody but its own operator updates. */
function Upgrade({ node, version, refresh, joined }: { node: MachineNode; version: string; refresh: () => Promise<void>; joined: boolean }) {
  const { busy, act } = useAct();
  const say = useSay();
  const last = node.latest_upgrade;
  if (node.is_embedded) return null;
  if (joined) return node.version_status === "outdated" && version && node.worker_version !== version ? <><div className="st wait"><i /><span>{T(`版本 ${node.worker_version ?? "?"}，和这里的 ${version} 不一样`, `Version ${node.worker_version ?? "?"}, not the ${version} used here`)}</span></div>
    <p className="h">{T("到那台电脑上更新 BrainSwat。", "Update BrainSwat on that computer.")}</p></> : null;
  if (last?.state === "in_progress") return <div className="st run"><i /><span>{last.waiting_idle ? T("等它做完手上的任务就升级", "Upgrades once its task is done") : T("正在升级", "Upgrading")}</span></div>;
  if (last?.state === "lost") return <div className="st wait"><i /><span>{T("升级后没有连回来。到那台电脑上看 BrainSwat 是否在运行。", "It did not come back after the upgrade. Check on that computer whether BrainSwat runs.")}</span></div>;
  const failed = last?.state === "failed" && last.detail;
  if (node.version_status !== "outdated" && !(node.version_status === "unknown" && node.node_status === "ONLINE")) return null;
  const why = node.upgrade_unavailable_reason;
  return <>
    <div className="st wait"><i /><span>{T(`版本 ${node.worker_version ?? "?"}，和这里的 ${version} 不一样`, `Version ${node.worker_version ?? "?"}, not the ${version} used here`)}</span></div>
    {failed && <p className="h">{T("上次升级没有成功：", "The last upgrade failed: ")}{last!.detail}</p>}
    {node.upgrade_available ? <div className="acts"><button disabled={busy} onClick={async () => {
      if (await sure({ title: T(`升级 ${node.node_id}？`, `Upgrade ${node.node_id}?`), text: T("它会装上这里的版本，然后重启。没能启动时会自动退回旧版本。", "It installs the version used here and restarts. If that fails it goes back to the old one."), act: T("升级", "Upgrade") })) void act(async () => {
        await api(`/api/live/nodes/${q(node.node_id)}/upgrade`, "POST"); say(T("已请求升级", "Upgrade requested")); await refresh();
      });
    }}>{T(`升级到 ${version}`, `Upgrade to ${version}`)}</button></div> : why && <p className="h">{WHY[why] ? T(...WHY[why]!) : why}</p>}
  </>;
}

function Standing({ node }: { node: MachineNode }) {
  const online = node.node_status === "ONLINE";
  const seen = node.last_seen_at ? clock(new Date(node.last_seen_at * 1000).toISOString()) : "";
  return <><h3>{node.node_id}{node.is_embedded && <small>{PHONE ? T("运行 BrainSwat 的电脑", "Runs BrainSwat") : T("这台电脑", "This computer")}</small>}</h3>
    <div className={`st ${online ? "ok" : "off"}`}><i /><span>{online ? T("在线", "Online") : T("离线", "Offline")}{!online && seen && T(`，上次在线 ${seen}`, `, last seen ${seen}`)}</span></div></>;
}

function Machine({ node, version, refresh, joined }: { node: MachineNode; version: string; refresh: () => Promise<void>; joined: boolean }) {
  const { busy, act } = useAct();
  const say = useSay();
  const online = node.node_status === "ONLINE";
  const tools = node.discovered_tools.filter((t) => t.executor_type !== "mock" && (t.available || (!joined && MANAGED.includes(cliOf(t.executor_type, t.binary)))));
  const issues = (node.env_probe?.issues ?? []).filter((x) => x.name.split(".").at(-1) !== "node"); // that one is about testing BrainSwat itself
  const check = () => act(async () => {
    const started = await api<{ diag_id: string }>(`/api/live/nodes/${q(node.node_id)}/diagnostics`, "POST", { kind: "probe" });
    await operation(started.diag_id);
    await refresh();
    say(T("检查完了，上面是最新状态", "Checked; this is its state now"));
  });
  const remove = async () => {
    const load = node.executors.reduce((n, x) => n + (x.current_load ?? 0), 0);
    if (await sure({ title: T(`移除 ${node.node_id}？`, `Remove ${node.node_id}?`), act: T("移除", "Remove"), danger: true, text: T(`它不再接任务${load ? (joined ? "，正在做的会中断" : "，正在做的会做完") : ""}。${joined ? "要让它再来帮忙，到它上面重新点「加入」。它自己的项目和文件不会动。" : "要重新加入得再配对一次。那台电脑上的文件不会动。"}`,
      `It takes no more tasks${load ? (joined ? "; those under way are cut off" : "; those under way finish") : ""}. ${joined ? "To have it help again, press Join on that computer. Its own projects and files stay." : "Joining again needs a new join command. Files on that computer stay."}`) })) void act(async () => {
      const done = await api<{ stranded_task_ids: string[] }>(`/api/live/nodes/${q(node.node_id)}/retire`, "POST", {});
      await refresh();
      say(done.stranded_task_ids.length ? T(`已移除。${done.stranded_task_ids.length} 个任务没有别的电脑能做，要改派。`, `Removed. ${done.stranded_task_ids.length} tasks have no other computer; give them to another agent.`) : T("已移除", "Removed"));
    });
  };
  return <div className="machine"><Standing node={node} />
    <Upgrade node={node} version={version} refresh={refresh} joined={joined} />
    {issues.map((x, i) => <p className="h" key={i}>{x.detail || x.name}</p>)}
    {tools.map((t) => <ToolLine key={t.executor_type + t.binary} node={node} tool={t} refresh={refresh} />)}
    {joined && <p className="h">{T("安装和更新 Agent，要到那台电脑上做。", "Agents are installed and updated on that computer itself.")}</p>}
    <div className="acts">{online && <button disabled={busy} onClick={() => void check()}>{busy ? T("正在检查…", "Checking…") : T("重新检查", "Check again")}</button>}
      {!node.is_embedded && <button className="ghost" disabled={busy} onClick={remove}>{T("移除这台电脑", "Remove this computer")}</button>}</div></div>;
}

const Looked = ({ nodes, refresh, onClose }: { nodes: MachineNode[]; refresh: () => Promise<void>; onClose: () => void }) => {
  useEffect(() => whileSeen(() => void refresh(), 5000), [refresh]);
  return <Dialog title={T("电脑", "Computers")} onClose={onClose}>{nodes.map((n) => <div className="machine" key={n.node_id}><Standing node={n} /></div>)}
    <p className="h">{T("添加和更改要在电脑上做。", "Adding and changing them is done on the computer.")}</p></Dialog>;
};
export const Machines = (props: Parameters<typeof Managed>[0]) => (PHONE ? <Looked {...props} /> : <Managed {...props} />);
function Managed({ nodes, snap, onClose, refresh, tick, onTailscale }: { refresh: () => Promise<void>; nodes: MachineNode[]; snap: Snapshot; onClose: () => void; tick: number; onTailscale: () => void }) {
  const { doc: tailnet } = useTailnet(tick);
  const joined = new Set(tailnet?.helpers.map((h) => h.node_id));
  const { data } = useRead<{ version: string }>("/api/live/about");
  // Upgrades and new computers change nothing the event stream reports, so the list is read again while it is open.
  useEffect(() => whileSeen(() => void refresh(), 5000), [refresh]);
  return (
    <Dialog title={T("电脑", "Computers")} onClose={onClose}>
      {nodes.map((n) => <Machine key={n.node_id} node={n} version={data?.version ?? ""} refresh={refresh} joined={joined.has(n.node_id)} />)}
      {snap.project_id && <Offers projectId={snap.project_id} onJoined={refresh} />}
      <AddComputer snap={snap} known={nodes.length} tailnet={tailnet} onTailscale={onTailscale} />
      <NetworkCheck nodes={nodes} tailnet={tailnet} />
      {data && <p className="h">BrainSwat {data.version} · <a href="/app/assets/licenses.txt" target="_blank" rel="noreferrer">{T("用到的开源软件", "Open-source software used")}</a></p>}
    </Dialog>
  );
}
