// The coding agents a computer has: found, installed, updated, signed in.
import { useState } from "react";
import { ApiError, api, operation, pause, q } from "./api";
import { AgentSignIn } from "./AgentSignIn";
import { T } from "./i18n";
import { installFailure, installStep, type InstallFailure } from "./installText";
import { nodeComesAlong } from "./nodeText";
import { cliOf, signedOutText } from "./signIn";
import type { MachineNode, Tool } from "./types";
import { Icon, useAct, useSay } from "./ui";
import { trouble as troubleOf } from "./workbuddy";
import { sure } from "./controls";

/** Those BrainSwat can install and update itself. */
export const MANAGED = ["claude_code", "codex", "agy", "dsh", "codebuddy"];

/** Those that can plan; any other agent only works on tasks. */
export const PLANNERS = ["claude_code", "codex", "agy", "dsh"];

/** What a package is, where its name does not say it. */
const CONTENTS: Record<string, [string, string]> = {
  dsh: ["这会从 npm 安装 DeepSeek 官方的命令行，装好后约占 840 MB。", "This installs DeepSeek's own command line from npm; it takes about 840 MB."],
  codebuddy: ["这会从 npm 安装腾讯的 CodeBuddy Code，也就是 WorkBuddy 的命令行，大约 420 MB。", "This installs CodeBuddy Code by Tencent from npm: the command line of WorkBuddy, about 420 MB."],
};

const CLI: Record<string, [string, string]> = {
  installed: ["装好了", "Installed"], updated: ["已更新", "Updated"], already_current: ["已经是最新的", "Already the newest version"],
};

/** What went wrong stays on the agent's line until it is tried again, also when the dialog is closed in between. */
const failures = new Map<string, InstallFailure>();

/** The computer reports its programs a few seconds after an installer has ended; until then the list still has the old state. */
async function settled(node: MachineNode, tool: Tool): Promise<void> {
  for (let tries = 0; tries < 15; tries += 1) {
    const { nodes } = await api<{ nodes: MachineNode[] }>("/api/live/nodes");
    const now = nodes.find((n) => n.node_id === node.node_id)?.discovered_tools.find((t) => t.binary === tool.binary && t.executor_type === tool.executor_type);
    if (now?.available && now.version !== tool.version) return;
    await pause(1000);
  }
}

/** One coding agent of a computer: its version, what it needs, and installing or updating it. */
export function ToolLine({ node, tool, refresh, update: offered = true }: { node: MachineNode; tool: Tool; refresh: () => Promise<void>; update?: boolean }) {
  const [state, setState] = useState("");
  const [, shown] = useState(0);
  const { busy, act } = useAct();
  const say = useSay();
  const cli = cliOf(tool.executor_type, tool.binary);
  const managed = MANAGED.includes(cli);
  const update = tool.available;
  const command = update ? tool.update_command : tool.install_command;
  const trouble = tool.available ? null : troubleOf(tool.detail, node.is_embedded);
  const blocked = Boolean(trouble && !trouble.install);
  const key = `${node.node_id}/${cli}`;
  const noted = failures.get(key);
  const failed = noted?.update === update && !state ? noted : null;
  const link = failed?.link ?? trouble?.link;
  const note = (failure: InstallFailure | null) => { if (failure) failures.set(key, failure); else failures.delete(key); shown((n) => n + 1); };
  const can = managed && !node.tailnet && !blocked && node.node_status === "ONLINE" && (update ? tool.update_supported : tool.install_supported) !== false && command;
  const run = async () => {
    const where = node.is_embedded ? T("这台电脑", "this computer") : node.node_id;
    const what = update ? "" : [CONTENTS[cli] && T(...CONTENTS[cli]!), nodeComesAlong(tool.detail, node.is_embedded)].filter(Boolean).map((text) => `\n\n${text}`).join("");
    if (!(await sure({ title: update ? T(`更新 ${tool.name}？`, `Update ${tool.name}?`) : T(`安装 ${tool.name}？`, `Install ${tool.name}?`), act: update ? T("更新", "Update") : T("安装", "Install"),
      text: <>{T(`会在${node.is_embedded ? where : ` ${where} `}上执行：`, `This runs on ${where}:`)}<code className="cmd">{command}</code>{what.trim()}</> }))) return;
    void act(async () => {
      note(null);
      setState(installStep(null, update));
      try {
        const started = await api<{ diag_id: string }>(`/api/live/nodes/${q(node.node_id)}/cli/${q(cli)}/${update ? "update" : "install"}`, "POST");
        const result = await operation(started.diag_id, (_, now) => setState(installStep(now, update)));
        const [, code = "", rest = ""] = /^([a-z_]+):\s*([\s\S]*)$/.exec(String(result.summary ?? "")) ?? [];
        if (code === "installed" || code === "updated") { setState(T("装好了，正在检查…", "Installed; checking…")); await settled(node, tool); }
        const why = troubleOf(rest);
        say(why ? why.text : CLI[code] ? T(...CLI[code]!) + (code !== "installed_not_on_path" && rest ? ` · ${rest}` : "") : String(result.summary ?? T("完成", "Done")));
      } catch (err) {
        const result = (err instanceof ApiError ? err.detail : null) as { summary?: string; output_log?: string } | null;
        const why = troubleOf(result?.summary, node.is_embedded);
        note(why ? { text: why.text, said: "", update } : result?.summary ? installFailure(result.summary, result.output_log ?? "", command!, update) : { text: (err as Error).message, said: "", update });
      } finally { setState(""); await refresh(); }
    });
  };
  const out = tool.available && tool.login_state === "logged_out";
  const label = <>{tool.name.replace(/ (CLI( \/ SDK)?|\(ACP\))$/, "")}
    <small>{state || trouble?.text || (!tool.available ? T("没有安装", "Not installed") : [tool.version?.match(/\d+(\.\d+)+/)?.[0], out && signedOutText()].filter(Boolean).join(" · "))}</small></>;
  const what = failed ? T("再试一次", "Try again") : update ? T("更新", "Update") : T("安装", "Install");
  const button = can && (offered || !update) && <button type="button" className="sym" disabled={busy} aria-busy={Boolean(state)} onClick={run} title={what} aria-label={`${what} ${tool.name}`}><Icon name={update ? "renew" : "get"} /></button>;
  const why = failed && <div className="signin"><div className="st bad" role="alert"><i /><span>{failed.text}</span></div>
    {failed.said && <details><summary>{T("看安装程序说了什么", "What the installer said")}</summary><pre>{failed.said}</pre></details>}</div>;
  if (out) return <><AgentSignIn cli={cli} node={node} refresh={refresh} inList={{ label, more: button }} />{why}</>;
  return <><div className="t tool"><div>{label}</div>{button}
    {link && <a href={link} target="_blank" rel="noreferrer">{T("下载 Node.js", "Get Node.js")}</a>}
    {!can && !blocked && managed && tool.docs_url && !update && <a href={tool.docs_url} target="_blank" rel="noreferrer">{T("怎么安装", "How to install")}</a>}</div>{why}</>;
}
