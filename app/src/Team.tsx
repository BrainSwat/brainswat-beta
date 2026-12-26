import { useState } from "react";
import { flushSync } from "react-dom";
import { agentName, type Desk } from "./Actions";
import { AgentSignIn } from "./AgentSignIn";
import { api, q } from "./api";
import { REACHES, TYPES, changed, cutOff, envKind, envState, envUse, envWhere, formOf, found, holdText, isChoice, isComplete, isHere, runners, toEnv, type Checked, type EnvForm } from "./env";
import { PHONE } from "./frame";
import { T, clock } from "./i18n";
import { plansNow } from "./model";
import { drop, edgeOf, link } from "./links";
import { cliOf, signedOutText } from "./signIn";
import { plainTitle } from "./taskTalk";
import { MANAGED, ToolLine } from "./Tools";
import type { Entity, EnvHold, MachineNode, StudioState, Tool } from "./types";
import { Dialog, useAct, useSay } from "./ui";
import { canvasOf, editState } from "./workspace";
import { sure, Select } from "./controls";

const slug = (s: string) => s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
const free = (base: string, taken: Set<string>) => { let id = base.slice(0, 30); for (let n = 2; taken.has(id); n += 1) id = `${base.slice(0, 27)}-${n}`; return id; };
const PRODUCT: Record<string, string> = { claude_code: "Claude Code", codex: "Codex", agy: "AGY", dsh: "DeepSeek Harness", codebuddy: "WorkBuddy" };
const rank = (tool: Tool) => { const at = Object.keys(PRODUCT).indexOf(cliOf(tool.executor_type, tool.binary)); return at < 0 ? 99 : at; };
export const nameOf = (tool: Tool) => PRODUCT[cliOf(tool.executor_type, tool.binary)] ?? tool.name.replace(/ (CLI|\(ACP\))$/, "");

/** Put an agent on the project's canvas: it may change the code, and every planner there may give it tasks. */
function join(state: StudioState, desk: Desk, entityId: string): void {
  const canvas = canvasOf(state, desk.projectId)!;
  if (canvas.cards.some((c) => c.entity_id === entityId)) return;
  const project = canvas.cards.find((c) => c.kind === "project" && state.inventory.projects!.some((p) => p.id === c.entity_id && p.project_id === desk.projectId))!;
  const planners = canvas.cards.map((c) => c.entity_id).filter((id) => { const e = state.inventory.agents!.find((a) => a.id === id); return e && plansNow(e, desk.ws.brains); });
  const others = canvas.cards.filter((c) => c.kind === "agent" && !planners.includes(c.entity_id));
  const low = others.sort((a, b) => b.y - a.y)[0];
  canvas.cards.push({ entity_id: entityId, kind: "agent", x: low?.x ?? project.x - 340, y: low ? low.y + 220 : project.y, canvas_prompt_override: "" });
  canvas.edges.push({ id: `edge-${entityId}-${project.entity_id}`, source: entityId, target: project.entity_id, permission: "worktree-rw", direction: "bidirectional", note: "" });
  for (const p of planners) canvas.edges.push({ id: `edge-${p}-${entityId}`, source: p, target: entityId, permission: "delegate", direction: "directed", note: "" });
}

function OwnCommand({ nodes, busy, onAdd }: { nodes: MachineNode[]; busy: boolean; onAdd: (node: MachineNode, tool: Tool) => void }) {
  const [name, setName] = useState("");
  const [cmd, setCmd] = useState("");
  const [where, setWhere] = useState(nodes[0]?.node_id ?? "");
  const node = nodes.find((n) => n.node_id === where);
  return <details><summary>{T("别的命令行 Agent", "Another command-line agent")}</summary><form onSubmit={(e) => { e.preventDefault();
    if (node) onAdd(node, { name: name.trim(), executor_type: "custom", binary: "", version: null, available: true, command_template: cmd.trim(), recommended_agent_id: `local-${slug(name) || "agent"}` });
  }}>
    <label>{T("名字", "Name")}<input value={name} maxLength={40} onChange={(e) => setName(e.target.value)} /></label>
    <label>{T("运行一次任务的命令", "Command that runs one task")}<input value={cmd} placeholder="aider --yes --message-file {prompt_file}" onChange={(e) => setCmd(e.target.value)} /></label>
    <p className="h">{T("{prompt_file} 会换成写着任务要求的文件。命令要能自己做完再退出，中途不提问。", "{prompt_file} becomes the file with the task. The command must finish on its own without asking questions.")}</p>
    {nodes.length > 1 && <label>{T("在哪台电脑上", "On which computer")}<Select value={where} onChange={(e) => setWhere(e.target.value)}>{nodes.map((n) => <option key={n.node_id}>{n.node_id}</option>)}</Select></label>}
    <div className="acts"><button disabled={busy || !name.trim() || !cmd.includes("{prompt_file}")}>{T("加入", "Add")}</button></div></form></details>;
}

export function AddToCanvas({ desk, onClose }: { desk: Desk; onClose: () => void }) {
  const { ws } = desk;
  const { busy, act } = useAct();
  const say = useSay();
  const [env, setEnv] = useState(false);
  const here = new Set(desk.entities.map((e) => e.id));
  const agents = ws.state.inventory.agents ?? [];
  const online = ws.nodes.filter((n) => n.node_status === "ONLINE");
  const taken = new Set([...agents.map((a) => a.id), ...ws.nodes.flatMap((n) => [...n.configured_executors, ...n.executors].map((x) => x.agent_id))]);
  const done = async (name: string) => { await desk.refresh(); say(T(`${name} 已加入`, `${name} joined`)); };
  const bring = (e: Entity) => void act(async () => { await editState((s) => join(s, desk, e.id)); await done(e.name); });
  const fresh = async (node: MachineNode, tool: Tool) => {
    if (tool.executor_type === "acp" && tool.binary === "opencode" && !(await sure({ title: T("加入 OpenCode？", "Add OpenCode?"), text: T("它的免费模型会把代码发给模型提供方。", "Its free models send code to the model provider."), act: T("加入", "Add it") }))) return;
    void act(async () => {
      const base = tool.recommended_agent_id ?? `local-${slug(tool.binary)}-1`;
      const id = free(node.is_embedded ? base : `${slug(node.node_id).slice(0, 14)}-${base.replace(/^local-/, "")}`, taken);
      const plain = node.is_embedded ? nameOf(tool) : T(`${nameOf(tool)}（${node.node_id}）`, `${nameOf(tool)} (${node.node_id})`);
      let name = plain;
      for (let n = 2; agents.some((a) => a.name === name); n += 1) name = `${plain} ${n}`;
      await api(`/api/live/nodes/${q(node.node_id)}/executors`, "POST", {
        agent_id: id, name, executor_type: tool.executor_type, adapter_mode: tool.adapter_mode ?? "cli_exec", binary: tool.binary || undefined, enabled: true, max_concurrency: 1,
        ...(tool.command_template ? { command_template: tool.command_template } : {}), ...(tool.command ? { command: tool.command } : {}),
      });
      await editState((s) => {
        s.inventory.agents!.push({ id, kind: "agent", agent_id: id, name, role: "worker", provider: { type: tool.executor_type === "custom" ? "custom_cli" : tool.executor_type },
          connector: { type: node.is_embedded ? "local" : "tailscale_worker", endpoint: `${node.node_id}://${id}`, host_env_id: null }, visibility_depth: "2", summary_hint: "", base_prompt: "" });
        join(s, desk, id);
      });
      await done(name);
    });
  };
  // Agents already set up, wherever they run, that this project does not use yet.
  const idle = agents.filter((a) => !here.has(a.id) && a.provider?.type !== "mock"
    && (ws.snap.workers.some((w) => w.agent_id === (a.agent_id ?? a.id) && w.executor_type !== "mock") || ws.nodes.some((n) => n.configured_executors.some((x) => x.agent_id === (a.agent_id ?? a.id)))));
  const known = online.find((n) => n.is_embedded)?.discovered_tools ?? [];
  const absent = (node: MachineNode) => (node.tailnet ? [] : node.discovered_tools).filter((t) => !t.available && MANAGED.includes(cliOf(t.executor_type, t.binary))).sort((a, b) => rank(a) - rank(b));
  const missing = known.filter((t) => !t.available && t.executor_type !== "mock" && !MANAGED.includes(cliOf(t.executor_type, t.binary))).map(nameOf);
  const envs = (ws.state.inventory.envs ?? []).filter((e) => !here.has(e.id));
  if (env) return <EnvDialog desk={desk} onClose={onClose} />;
  return <Dialog title={T("加到画布", "Add to the canvas")} onClose={onClose}>
    <h3>Agent</h3>
    {idle.map((e) => <div key={e.id} className="t tool"><div>{e.name}<small>{T("已经设置好，这个项目还没用它", "Set up already, not used in this project")}</small></div><button disabled={busy} onClick={() => bring(e)}>{T("加入", "Add")}</button></div>)}
    {online.map((node) => <div key={node.node_id}>{online.length > 1 && <p className="h">{node.is_embedded ? T("这台电脑", "This computer") : node.node_id}</p>}
      {node.discovered_tools.filter((t) => t.available && t.executor_type !== "mock").sort((a, b) => rank(a) - rank(b)).map((tool) => {
        const used = agents.filter((a) => a.connector?.endpoint.startsWith(`${node.node_id}://`) && node.configured_executors.some((x) => x.agent_id === (a.agent_id ?? a.id) && x.executor_type === tool.executor_type && (x.executor_type !== "acp" || x.binary === tool.binary))).length;
        const out = tool.login_state === "logged_out";
        const add = <button disabled={busy} onClick={() => fresh(node, tool)}>{used ? T("再加一个", "Add another") : T("加入", "Add")}</button>;
        if (out) return <AgentSignIn key={tool.binary} cli={cliOf(tool.executor_type, tool.binary)} node={node} refresh={desk.refresh} inList={{ label: <>{nameOf(tool)}<small>{signedOutText()}</small></>, more: !used && add }} />;
        return <div key={tool.binary} className="t tool"><div>{nameOf(tool)}{used > 0 && <small>{T("再加一个，和现有的共用登录和额度", "One more, sharing the same sign-in and quota")}</small>}</div>{add}</div>;
      })}
      {absent(node).map((tool) => <ToolLine key={tool.binary} node={node} tool={tool} refresh={desk.refresh} />)}</div>)}
    {missing.length > 0 && <p className="h">{T(`也可以用 ${missing.join("、")}：自己装好并登录，再到「电脑」里点「重新检查」。`, `${missing.join(", ")} can join too: install and sign in to it yourself, then use “Check again” under Computers.`)}</p>}
    <OwnCommand nodes={online} busy={busy} onAdd={fresh} />
    <h3>{T("能运行命令的地方", "Places to run commands")}</h3>
    <p className="h">{T("让 Agent 在服务器、容器或 WSL 里运行命令，比如测试和部署。", "Lets agents run commands on a server, in a container or in WSL, such as tests and deployments.")}</p>
    {envs.map((e) => <div key={e.id} className="t tool"><div>{e.name}<small>{envWhere(e, ws.nodes)}</small></div><button disabled={busy} onClick={() => void act(async () => { await editState((s) => place(s, desk, e.id)); await done(e.name); })}>{T("加入", "Add")}</button></div>)}
    <div className="acts"><button onClick={() => setEnv(true)}>{T("连接服务器、Docker 或 WSL…", "Connect a server, Docker or WSL…")}</button></div>
  </Dialog>;
}

/* ---------------- an agent's place on this canvas ---------------- */

const between = (desk: Desk, a: string, b: string) => edgeOf(desk.ws.state, desk.projectId, a, b)?.permission ?? "";

/** The joined computer this agent runs on, where it cannot reach the environment from there. */
const cutOffAt = (agent: Entity, env: Entity, desk: Desk) => cutOff(desk.ws.snap.workers.find((w) => w.agent_id === (agent.agent_id ?? agent.id))?.node_id ?? agent.connector?.endpoint.split("://")[0], env, desk.ws.nodes);

function EnvAccess({ agent, env, desk, label }: { agent: Entity; env: Entity; desk: Desk; label: string }) {
  const { busy, act } = useAct();
  const now = between(desk, agent.id, env.id);
  const away = cutOffAt(agent, env, desk);
  if (away) return <div className="lbl">{label}<p className="h">{T(`它在 ${away} 上，用不了这个环境。`, `It runs on ${away} and cannot use this environment.`)}</p></div>;
  return <label className="lbl">{label}<Select disabled={busy} value={now === "hosted-on" ? "inspect-only" : now} onChange={(e) => { const next = e.target.value || null; void act(async () => { await editState((s) => link(s, desk.projectId, agent.id, env.id, next)); await desk.refresh(); }); }}>
    <option value="">{T("不能用", "May not use it")}</option><option value="inspect-only">{T("只能查看状态", "May look at its state")}</option><option value="exec">{T("可以运行命令、传文件", "May run commands and transfer files")}</option></Select></label>;
}

export function Place({ agent, desk, onGone }: { agent: Entity; desk: Desk; onGone: () => void }) {
  const { busy, act } = useAct();
  const say = useSay();
  const project = desk.entities.find((e) => e.kind === "project" && e.project_id === desk.projectId);
  const card = canvasOf(desk.ws.state, desk.projectId)?.cards.find((c) => c.entity_id === agent.id);
  const saved = card?.canvas_prompt_override ?? "";
  const [note, setNote] = useState(saved);
  if (!project || !card) return null;
  const plans = plansNow(agent, desk.ws.brains);
  const envs = desk.entities.filter((e) => e.kind === "env");
  const far = envs.filter((env) => cutOffAt(agent, env, desk));
  return <>
    <h4>{T("在这个项目里", "In this project")}</h4>
    {far.length > 0 && <p className="h">{T(`它在 ${cutOffAt(agent, far[0]!, desk)} 上，用不了这些环境：${far.map((e) => e.name).join("、")}。`, `It runs on ${cutOffAt(agent, far[0]!, desk)} and cannot use these environments: ${far.map((e) => e.name).join(", ")}.`)}</p>}
    {envs.filter((env) => !far.includes(env)).map((env) => <EnvAccess key={env.id} agent={agent} env={env} desk={desk} label={env.name} />)}
    <form onSubmit={(e) => { e.preventDefault(); void act(async () => {
      await editState((s) => { const c = canvasOf(s, desk.projectId)?.cards.find((x) => x.entity_id === agent.id); if (c) c.canvas_prompt_override = note.trim(); });
      await desk.refresh(); say(T("已保存，从下一个任务开始生效", "Saved; it applies from the next task"));
    }); }}><label className="lbl">{T("给它的说明", "Instructions for it")}
      <textarea rows={3} maxLength={4000} value={note} onChange={(e) => setNote(e.target.value)} placeholder={T("例如：你负责前端，改动要兼容手机", "For example: you do the front end; keep it working on phones")} /></label>
      {note.trim() !== saved && <div className="acts"><button disabled={busy}>{T("保存", "Save")}</button></div>}</form>
    <div className="acts">{plans ? <p className="h">{T("它在规划。要把它从画布拿掉，先让它不再规划。", "It plans. To take it off the canvas, let it stop planning first.")}</p>
      : <button type="button" className="ghost out" disabled={busy} onClick={() => {
        void act(async () => { if (!(await takeOff(agent, desk))) return; onGone(); say(T("已拿掉，点画布上的「添加」可以加回来", "Taken off; “Add” on the canvas brings it back")); });
      }}>{T("从画布拿掉", "Take off the canvas")}</button>}</div>
  </>;
}

/** Take a card off the canvas, as the Delete key and the button do. Returns what puts it back, or null when it stays. */
export async function takeOff(entity: Entity, desk: Desk): Promise<(() => Promise<void>) | null> {
  if (entity.kind === "project") throw new Error(T("项目不能从自己的画布拿掉。要收起它，用项目设置里的归档。", "A project stays on its own canvas. To put it away, archive it in its settings."));
  if (entity.kind === "agent") {
    if (plansNow(entity, desk.ws.brains)) throw new Error(T(`${entity.name} 在规划。先在它的设置里让它不再规划。`, `${entity.name} plans. Let it stop planning in its settings first.`));
    const open = (desk.ws.snap.snapshot?.runs ?? []).flatMap((r) => r.tasks).filter((t) => t.target_agent === (entity.agent_id ?? entity.id) && ["QUEUED", "LEASED", "RUNNING", "BLOCKED_DEPS", "AWAITING_APPROVAL"].includes(t.status)).length;
    if (open && !(await sure({ title: T(`把 ${entity.name} 从画布拿掉？`, `Take ${entity.name} off the canvas?`), text: T(`它还有 ${open} 个没做完的任务，拿掉后要改派给别人。`, `It has ${open} unfinished tasks, which need another agent then.`), act: T("拿掉", "Take off"), danger: true }))) return null;
  }
  const canvas = canvasOf(desk.ws.state, desk.projectId)!;
  const card = canvas.cards.find((c) => c.entity_id === entity.id);
  const edges = canvas.edges.filter((e) => e.source === entity.id || e.target === entity.id);
  await editState((s) => drop(s, desk.projectId, entity.id));
  await desk.refresh();
  return async () => {
    await editState((s) => {
      const now = canvasOf(s, desk.projectId);
      if (!now || !card || now.cards.some((c) => c.entity_id === entity.id)) return;
      now.cards.push(card);
      const there = new Set(now.cards.map((c) => c.entity_id));
      now.edges.push(...edges.filter((e) => there.has(e.source) && there.has(e.target)));
    });
    await desk.refresh();
  };
}

/* ---------------- environments ---------------- */

function place(state: StudioState, desk: Desk, id: string): void {
  const canvas = canvasOf(state, desk.projectId)!;
  if (canvas.cards.some((c) => c.entity_id === id)) return;
  const right = canvas.cards.filter((c) => c.kind !== "agent").sort((a, b) => b.y - a.y)[0]!;
  canvas.cards.push({ entity_id: id, kind: "env", x: right.x, y: right.y + 240, canvas_prompt_override: "" });
}

function EnvFields({ start, desk, busy, label, onSave, children }: { start: EnvForm; desk: Desk; busy: boolean; label: string; onSave: (form: EnvForm, change: ReturnType<typeof changed>) => Promise<true | undefined>; children?: React.ReactNode }) {
  const [f, setF] = useState(start);
  const [saved, setSaved] = useState(start);
  const set = (patch: Partial<EnvForm>) => setF((now) => ({ ...now, ...patch }));
  const { nodes } = desk.ws;
  const [ssh, local, older] = [f.env_type === "ssh", f.env_type === "local", !isChoice(f.env_type)];
  const others = runners(saved.worker_node_id, nodes);
  const here = isHere(saved.worker_node_id, nodes) ? saved.worker_node_id : ""; // stored as it was, unless another one is chosen
  return <form className="env" onSubmit={(e) => { e.preventDefault(); void onSave(f, changed(saved, f)).then((done) => { if (done) setSaved(f); }); }}>
    {older ? <div className="setrow still"><span>{T("类型", "Type")}</span><span>{envKind(f, nodes)}</span></div>
      : <div className="seg">{TYPES.map(([v, zh, en]) => <button type="button" key={v} aria-pressed={v === f.env_type} onClick={() => set({ env_type: v })}>{T(zh, en)}</button>)}</div>}
    {!local && <label className="lbl">{ssh || older ? T("地址", "Address") : f.env_type === "docker" ? T("容器名", "Container name") : T("发行版名称，不填用默认的", "Distribution; empty uses the default one")}
      <input type="text" value={f.host} onChange={(e) => set({ host: e.target.value })} placeholder={ssh || older ? "me@10.0.0.10" : f.env_type === "docker" ? "my-app" : "Ubuntu"} /></label>}
    {ssh && <><label className="lbl">{T("端口", "Port")}<input type="text" inputMode="numeric" value={f.port} onChange={(e) => set({ port: e.target.value.replace(/\D/g, "") })} placeholder="22" /></label>
      <label className="lbl">{T("~/.ssh/config 里的名字，没有就不填", "Name in ~/.ssh/config, if there is one")}<input type="text" value={f.credential_ref} onChange={(e) => set({ credential_ref: e.target.value })} /></label>
      <p className="h">{T("要能不输密码登录。这里不存密码。", "It must sign in without a password. No password is stored here.")}</p></>}
    <label className="lbl">{T("名字", "Name")}<input type="text" maxLength={80} value={f.name} onChange={(e) => set({ name: e.target.value })} placeholder={f.host || T("例如：测试服务器", "For example: test server")} /></label>
    <label className="lbl">{T("文件放在哪个文件夹", "Folder for files")}<input type="text" value={f.work_dir} onChange={(e) => set({ work_dir: e.target.value })} placeholder="/home/me/work" /></label>
    <p className="h">{T("Agent 只能往这个文件夹里传文件。不填就不能传。", "Agents may transfer files only inside it. Empty means no transfers.")}</p>
    {others.length > 0 && <label className="lbl">{local ? T("哪台电脑", "Which computer") : T("从哪台电脑连过去", "Which computer connects to it")}<Select value={f.worker_node_id} onChange={(e) => set({ worker_node_id: e.target.value })}>
      <option value={here}>{T("这台电脑", "This computer")}</option>{others.map((n) => <option key={n.id} value={n.id}>{n.gone ? T(`${n.id}（已经不在了）`, `${n.id} (no longer joined)`) : n.id}</option>)}</Select></label>}
    <label className="o"><input type="checkbox" checked={f.exclusive_only} onChange={(e) => set({ exclusive_only: e.target.checked })} /><span>{T("一次只运行一条命令", "One command at a time")}<small>{T("适合跑性能测试的电脑", "For computers that run benchmarks")}</small></span></label>
    <div className="acts"><button className="pri" disabled={busy || !isComplete(f)}>{label}</button>{children}</div>
  </form>;
}
/** `null`: nothing answered in time, so the last known state stands; `detail` says who did not answer. */
const check = async (id: string) => { const answer = await api<Checked>(`/api/envs/${q(id)}/probe`, "POST", {}); return { now: found(id, answer), detail: answer.probe.detail ?? "" }; };

function EnvDialog({ desk, onClose }: { desk: Desk; onClose: () => void }) {
  const { busy, act } = useAct();
  const say = useSay();
  return <Dialog title={T("连接服务器、Docker 或 WSL", "Connect a server, Docker or WSL")} onClose={onClose}>
    <EnvFields desk={desk} busy={busy} label={busy ? T("正在连接…", "Connecting…") : T("连接", "Connect")} start={formOf({})}
      onSave={(form) => act(async () => {
        const id = free(`env-${slug(form.name || form.host) || form.env_type}`, new Set((desk.ws.state.inventory.envs ?? []).map((e) => e.id)));
        await editState((s) => { s.inventory.envs!.push({ id, kind: "env", os: "linux", summary_hint: "", base_prompt: "", ...toEnv(form) }); place(s, desk, id); });
        const { now } = await check(id);
        await desk.refresh();
        flushSync(onClose); // what stays to be read must not go with the dialog
        if (now?.tone === "ok") say(T("连上了。在它的卡片里选谁可以用。", "Connected. Choose on its card who may use it."));
        else say(!now ? T("已加到画布，但这次检查没有等到回答。在它的卡片里可以再检查一次。", "Added, but the check got no answer. You can check again on its card.")
          : [T(`已加到画布。${now.text}`, `Added. ${now.text}`), now.why].filter(Boolean).join(T("：", ": ")), true);
        return true as const;
      })}><button type="button" className="ghost" onClick={onClose}>{T("取消", "Cancel")}</button></EnvFields>
  </Dialog>;
}

function Hold({ hold, waits, desk }: { hold: EnvHold; waits: boolean; desk: Desk }) {
  const task = (desk.ws.snap.snapshot?.runs ?? []).flatMap((r) => r.tasks).find((t) => t.task_id === hold.task_id);
  return <div className={`st ${waits ? "" : "run"}`}><i /><span>{agentName(desk, hold.agent_id)}{T("：", ": ")}{task ? <button type="button" className="link" onClick={() => desk.openTask(task.task_id)}>{plainTitle(task.title)}</button> : T("别的项目的任务", "a task of another project")}
    <small>{holdText(hold, waits)}</small></span></div>;
}

export function EnvStatus({ env, desk }: { env: Entity; desk: Desk }) {
  const { busy, act } = useAct();
  const say = useSay();
  const [missed, setMissed] = useState<string | null>(null); // the last check here got no answer
  const st = env.status;
  const now = envState(st);
  const { holders, waiting } = envUse(env.id, desk.ws.snap.env_locks);
  const users = desk.entities.filter((e) => e.kind === "agent" && between(desk, e.id, env.id));
  return <><h4>{T("现在", "Now")}</h4>
    <div className={`st ${now.tone}`}><i /><span>{now.text}{st?.last_probed_at && T(`，${clock(st.last_probed_at)} 检查`, `, checked ${clock(st.last_probed_at)}`)}</span></div>
    {now.why && <p className="h">{now.why}</p>}
    {!PHONE && <div className="acts"><button disabled={busy} onClick={() => void act(async () => { setMissed(null); const { now: r, detail } = await check(env.id); await desk.refresh(); if (r) say(r.text, r.tone !== "ok"); else setMissed(detail); })}>{busy ? T("正在检查…", "Checking…") : T("检查一下", "Check now")}</button>
      <button disabled={busy} onClick={() => void act(async () => { const r = await api<{ command: string; detail: string }>(`/api/envs/${q(env.id)}/open-terminal`, "POST", {}); say(r.detail); })}>{T("打开终端", "Open a terminal")}</button></div>}
    <div aria-live="polite">{missed !== null && <><p className="h">{st?.last_probed_at ? T("这次检查没有等到回答，上面是上一次的结果。", "This check got no answer. Above is what the last one found.") : T("这次检查没有等到回答。", "This check got no answer.")}</p>{missed && <p className="h">{missed.replace(/^\[via [^\]]*\]\s*/, "")}</p>}</>}</div>
    {holders.length + waiting.length > 0 && <><h4>{T("谁在用", "Who uses it now")}</h4>
      {holders.map((h, i) => <Hold key={`${h.task_id}-${i}`} hold={h} waits={false} desk={desk} />)}{waiting.map((h, i) => <Hold key={`w-${h.task_id}-${i}`} hold={h} waits desk={desk} />)}</>}
    <h4>{T("谁可以用", "Who may use it")}</h4>
    {!users.length && <p className="h">{T("还没有人。选一个 Agent，让它在这里运行命令。", "Nobody yet. Pick an agent to let it run commands here.")}</p>}
    {desk.entities.filter((e) => e.kind === "agent").map((a) => <EnvAccess key={a.id} agent={a} env={env} desk={desk} label={a.name} />)}</>;
}

export function EnvSettings({ env, desk, onGone }: { env: Entity; desk: Desk; onGone: () => void }) {
  const { busy, act } = useAct();
  const say = useSay();
  const others = desk.ws.state.canvases.filter((c) => c.id !== canvasOf(desk.ws.state, desk.projectId)?.id && c.cards.some((x) => x.entity_id === env.id)).length;
  return <><EnvFields key={env.id} desk={desk} busy={busy} label={T("保存", "Save")} start={formOf(env)}
    onSave={(_, change) => act(async () => {
      const elsewhere = REACHES.some((key) => key in change); // what a check found at the old address says nothing about this one
      await editState((s) => { const e = s.inventory.envs!.find((x) => x.id === env.id); if (e) { Object.assign(e, change); if (elsewhere) delete e.status; } });
      const now = elsewhere ? (await check(env.id)).now : null;
      await desk.refresh();
      say(now ? [T(`已保存。${now.text}`, `Saved. ${now.text}`), now.why].filter(Boolean).join(T("：", ": ")) : T("已保存", "Saved"), Boolean(now && now.tone !== "ok"));
      return true as const;
    })} />
    <div className="acts"><button disabled={busy} onClick={async () => {
      if (!(await sure(others ? { title: T(`把 ${env.name} 从画布拿掉？`, `Take ${env.name} off the canvas?`), text: T("别的项目还能用它。", "Other projects keep it."), act: T("拿掉", "Take off") } : { title: T(`删除 ${env.name}？`, `Delete ${env.name}?`), text: T("只删除这个连接，那台电脑上的东西不会动。", "Only the connection goes. Nothing on that computer changes."), act: T("删除", "Delete"), danger: true }))) return;
      void act(async () => { await editState((s) => { drop(s, desk.projectId, env.id); if (!others) s.inventory.envs = s.inventory.envs!.filter((e) => e.id !== env.id); }); onGone(); await desk.refresh(); say(T("已拿掉", "Removed")); });
    }}>{others ? T("从画布拿掉", "Take off the canvas") : T("删除", "Delete")}</button></div></>;
}
