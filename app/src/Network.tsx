import { useState } from "react";
import { api } from "./api";
import { T } from "./i18n";
import { entranceText, haltText, stageOf } from "./tailnetText";
import type { MachineNode, Tailnet } from "./types";
import { useAct } from "./ui";

export interface NetworkReport {
  network_mode: string; public_route_preserved: boolean; remediation: string | null;
  tailscale: { state: string; detail: string; restart_hint: string };
}
export interface Finding { tone: "ok" | "wait"; text: string; todo?: string; command?: string; link?: string }

/** What the check means for this set-up. Tailscale matters only when BrainSwat was started to be reached through it. */
export function networkFindings(report: NetworkReport, nodes: Pick<MachineNode, "node_id" | "node_status" | "is_embedded">[], tailnet: Tailnet | null = null): Finding[] {
  const { state, detail, restart_hint } = report.tailscale;
  const pairs = tailnet?.enabled ? tailnet : null; // switched on under Connections, where its part says more
  const away = nodes.filter((n) => !n.is_embedded && n.node_status !== "ONLINE").map((n) => n.node_id);
  const far: Finding[] = away.length ? [{ tone: "wait", text: T(`${away.join("、")} 没有连上`, `${away.join(", ")} ${away.length === 1 ? "is" : "are"} not connected`),
    todo: T("到那台电脑上看它是否开机、联网，BrainSwat 是否在运行。", "Check on that computer that it is on, has a network, and that BrainSwat is running.") }] : [];
  if (report.network_mode === "local" && pairs) {
    const stage = stageOf(pairs), ready = stage === "ready", shut = ready ? entranceText(pairs) : null;
    if (ready && !shut) return [{ tone: "ok", text: T("别的电脑通过 Tailscale 连到这里。", "Other computers connect through Tailscale.") }, ...far];
    const what = shut ?? (stage === "halted" ? haltText(pairs) : { text: T("Tailscale 还没有准备好。", "Tailscale is not set up yet.") });
    return [{ tone: "wait", text: what.text, todo: T("到「连接」里的 Tailscale 处理。", "See Tailscale under Connections.") }, ...far];
  }
  if (report.network_mode === "local") return [{ tone: "ok", text: T("不用处理。BrainSwat 只在这台电脑上工作，不需要 Tailscale。", "Nothing to do. BrainSwat works on this computer only, so Tailscale is not needed."),
    todo: T("想和你的其他电脑一起干活，在「连接」里启用 Tailscale。", "To work together with your other computers, switch on Tailscale under Connections.") }];
  if (report.network_mode !== "tailscale") return [{ tone: "ok", text: report.network_mode === "lan"
    ? T("别的电脑通过局域网连到这里，不需要 Tailscale。", "Other computers connect over the local network, so Tailscale is not needed.")
    : T("别的电脑通过公网地址连到这里，不需要 Tailscale。", "Other computers connect through the public address, so Tailscale is not needed.") }, ...far];

  const linux = restart_hint.startsWith("sudo ");
  const cut = T("别的电脑现在连不到这里。", "Other computers cannot reach this one now.");
  if (state === "not_installed") return [{ tone: "wait", text: T("这台电脑没有安装 Tailscale。", "Tailscale is not installed on this computer. ") + cut,
    todo: T("装好并登录，再检查一次。别的电脑也要登录同一个账号。", "Install it, sign in, then check again. The other computers must sign in to the same account."), link: "https://tailscale.com/download" }];
  if (state === "offline" && !detail.startsWith("BackendState=Running")) return [{ tone: "wait", text: T("Tailscale 离线。", "Tailscale is offline. ") + cut,
    todo: /NeedsLogin/.test(detail) ? T("它需要重新登录。登录后再检查一次。", "It needs you to sign in. Then check again.") : T("打开 Tailscale 并连接，再检查一次。", "Open Tailscale and connect, then check again."),
    command: linux ? "sudo tailscale up --accept-dns=false --accept-routes=false" : undefined }];
  if (state !== "online") return [{ tone: "wait", text: T("Tailscale 要重新启动。", "Tailscale needs a restart. ") + cut,
    todo: linux ? T("执行下面的命令，再检查一次。", "Run this command, then check again.") : T("退出 Tailscale 再打开，然后再检查一次。", "Quit Tailscale and open it again, then check again."), command: linux ? restart_hint : undefined }];
  const found: Finding[] = [{ tone: "ok", text: T("Tailscale 在线，别的电脑可以连到这里。", "Tailscale is online; other computers can reach this one.") }];
  if (!report.public_route_preserved) found.push({ tone: "wait", text: T("Tailscale 还接管了这台电脑的上网线路或域名解析，Agent 可能因此连不上模型。", "Tailscale also takes over this computer's internet route or name lookup, which can keep agents from reaching their models."),
    todo: T("执行下面的命令，只留下电脑之间的连接：", "This command keeps only the link between your computers:"), command: report.remediation ? `${linux ? "sudo " : ""}${report.remediation}` : undefined });
  return [...found, ...far];
}

export function NetworkCheck({ nodes, tailnet }: { nodes: MachineNode[]; tailnet: Tailnet | null }) {
  const [report, setReport] = useState<NetworkReport | null>(null);
  const { busy, act } = useAct();
  return <section className="network"><h3>{T("网络", "Network")}</h3>
    <div aria-live="polite">{report && networkFindings(report, nodes, tailnet).map((f) => <div key={f.text}><div className={`st ${f.tone}`}><i /><span>{f.text}</span></div>
      {f.todo && <p className="h">{f.todo}{f.link && <> <a href={f.link} target="_blank" rel="noreferrer">{T("去下载", "Download")}</a></>}</p>}{f.command && <pre className="cmd">{f.command}</pre>}</div>)}</div>
    <div className="acts"><button disabled={busy} onClick={() => { setReport(null); void act(async () => setReport(await api<NetworkReport>("/api/network/health?allow_loopback_dev=false"))); }}>
      {busy ? T("正在检查…", "Checking…") : T("检查网络", "Check the network")}</button></div></section>;
}
