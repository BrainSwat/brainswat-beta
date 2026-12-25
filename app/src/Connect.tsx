import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { api, q, useRead } from "./api";
import { T, clock } from "./i18n";
import { Dialog, useAct, useCopy, useSay } from "./ui";
import { sure, Select } from "./controls";
import { LetIn } from "./LetIn";
import { Tailscale, useTailnet } from "./Tailnet";
import type { MachineNode } from "./types";

/* ---------------- GitHub ---------------- */

export interface GitHubStatus {
  state: "not_connected" | "pending" | "connected" | "reconnect_needed" | "expired" | "denied" | "error"; enabled: boolean;
  login: string | null; user_code: string | null; verification_uri: string | null; retrying: boolean;
  install_url: string | null; revoke_url: string | null; reason: string | null; message: string | null;
}
interface Repo { full_name: string; private: boolean; can_push: boolean; clone_url: string; default_branch: string }
interface Repos { installations: { account: string; repositories: Repo[]; truncated: boolean; total_count: number }[]; truncated: boolean }

const WHY: Record<string, [string, string]> = {
  expired: ["验证码过期了，请重新开始。", "The code expired. Start again."], denied: ["你在 GitHub 上取消了授权。", "The request was cancelled on GitHub."],
  network: ["连不上 GitHub。", "GitHub could not be reached."], refresh_expired: ["保存的 GitHub 登录已经过期。", "The saved GitHub login has expired."],
  refresh_rejected: ["GitHub 不再接受保存的登录。", "GitHub no longer accepts the saved login."],
  user_lookup_failed: ["授权成功，但读不到账号名，没有保存。请重新开始。", "Approved, but the account name could not be read, so nothing was saved. Start again."],
};
const web = (url: string | null) => (url && /^https?:\/\//.test(url) ? url : undefined);

export function useGitHub() {
  const { data, error, read } = useRead<GitHubStatus>("/api/live/github/status");
  useEffect(() => {
    if (data?.state !== "pending") return;
    const timer = setInterval(() => void read(), 2000);
    return () => clearInterval(timer);
  }, [data?.state, read]);
  return { status: data, error, read };
}

export function GitHub({ status, error, read }: ReturnType<typeof useGitHub>) {
  const { busy, act } = useAct();
  const copy = useCopy();
  const go = (path: string, body?: unknown) => void act(async () => { await api(path, "POST", body).finally(read); });
  if (error) return <p className="err">{error}</p>;
  if (!status) return <p className="h">{T("正在读取…", "Loading…")}</p>;
  if (!status.enabled) return <><p className="h">{T("GitHub 连接已停用。", "The GitHub connection is switched off.")}</p>
    <div className="acts"><button disabled={busy} onClick={() => go("/api/live/integrations/github/enabled", { enabled: true })}>{T("启用", "Switch on")}</button></div></>;
  if (status.state === "pending") return <>
    <p>{T("在 GitHub 的页面输入这个验证码，然后同意授权：", "Enter this code on GitHub's page, then approve:")}</p>
    <p className="code">{status.user_code}</p>
    <div className="acts"><a className="btn pri" href={web(status.verification_uri)} target="_blank" rel="noreferrer">{T("打开 GitHub", "Open GitHub")}</a>
      <button onClick={() => void copy(status.user_code ?? "")}>{T("复制验证码", "Copy the code")}</button>
      <button className="ghost" disabled={busy} onClick={() => go("/api/live/github/login/cancel")}>{T("取消", "Cancel")}</button></div>
    <div className="st run"><i /><span>{status.retrying ? T("刚才没连上 GitHub，正在重试", "GitHub did not answer, trying again") : T("等你在 GitHub 上同意", "Waiting for you to approve on GitHub")}</span></div></>;
  if (status.state === "connected") return <>
    <div className="st ok"><i /><span>{T(`已连接 ${status.login ?? ""}`, `Connected as ${status.login ?? ""}`)}</span></div>
    <div className="acts">{web(status.install_url) && <a className="btn" href={web(status.install_url)} target="_blank" rel="noreferrer">{T("选择仓库", "Choose repositories")}</a>}
      <button disabled={busy} onClick={async () => { if (await sure({ title: T("断开 GitHub？", "Disconnect GitHub?"), text: T("这台电脑上保存的登录会被删除。", "The login saved on this computer is deleted."), act: T("断开", "Disconnect"), danger: true })) go("/api/live/github/disconnect"); }}>{T("断开", "Disconnect")}</button></div>
    {web(status.revoke_url) && <p className="h">{T("要撤销授权，到 ", "To revoke the authorisation, use ")}<a href={web(status.revoke_url)} target="_blank" rel="noreferrer">{T("GitHub 的设置页", "GitHub's settings")}</a>{T("。", ".")}</p>}</>;
  const why = status.reason && status.reason !== "not_connected" ? T(...(WHY[status.reason] ?? [status.message ?? status.reason, status.message ?? status.reason])) : "";
  return <>
    {why && <p className="err">{why}</p>}
    <p className="h">{T("连接后可以打开私有仓库、直接开 PR。只能访问你在 GitHub 上选的仓库，登录只保存在运行 BrainSwat 的电脑上。", "Lets you open private repositories and create pull requests. It reaches only the repositories you choose on GitHub, and the login stays on the computer that runs BrainSwat.")}</p>
    <div className="acts"><button disabled={busy} onClick={() => go("/api/live/github/login")}>{status.state === "not_connected" ? T("连接 GitHub", "Connect GitHub") : T("重新连接", "Connect again")}</button></div></>;
}

/** The repositories the login reaches, to open one as a project. */
export function RepoPicker({ onPick, installUrl }: { onPick: (repo: Repo) => void; installUrl: string | null }) {
  const { data, error, read } = useRead<Repos>("/api/live/github/repositories");
  const [find, setFind] = useState("");
  if (error) return <><p className="err">{error}</p><div className="acts"><button type="button" onClick={() => void read()}>{T("再试一次", "Try again")}</button></div></>;
  if (!data) return <p className="h">{T("正在读取仓库…", "Reading your repositories…")}</p>;
  const all = data.installations.flatMap((i) => i.repositories);
  const shown = all.filter((r) => r.full_name.toLowerCase().includes(find.trim().toLowerCase()));
  return <>
    {all.length > 6 && <input type="search" value={find} onChange={(e) => setFind(e.target.value)} placeholder={T("找仓库", "Find a repository")} aria-label={T("找仓库", "Find a repository")} />}
    <div className="pick">{shown.map((r) => <button type="button" key={r.full_name} onClick={() => onPick(r)}>{r.full_name}<small>{r.private ? T("私有", "Private") : T("公开", "Public")}{!r.can_push && T("，只读", ", read-only")}</small></button>)}</div>
    {!all.length && <p className="h">{T("还没有给 BrainSwat 选仓库。", "No repository has been chosen for BrainSwat yet.")}</p>}
    {(data.truncated || data.installations.some((i) => i.truncated)) && <p className="h">{T("仓库太多，没有全部列出。没有的可以直接贴地址。", "There are too many to list. Paste the address of one that is missing.")}</p>}
    <div className="acts">{web(installUrl) && <a className="btn" href={web(installUrl)} target="_blank" rel="noreferrer">{T("选择更多仓库", "Choose more repositories")}</a>}
      <button type="button" onClick={() => void read()}>{T("刷新", "Refresh")}</button></div></>;
}

/* ---------------- access tokens ---------------- */

/** Asks for the token of one git host. It is sent once and never shown again. */
export function TokenForm({ url, onSaved }: { url?: string; onSaved: () => void }) {
  const [host, setHost] = useState("");
  const [user, setUser] = useState("");
  const [token, setToken] = useState("");
  const { busy, act } = useAct();
  return <div className="inline"><div className="fields">
    {!url && <input type="text" value={host} onChange={(e) => setHost(e.target.value)} placeholder="gitlab.example.com" aria-label={T("网站", "Host")} />}
    <input type="password" autoComplete="off" value={token} onChange={(e) => setToken(e.target.value)} placeholder={T("访问令牌", "Access token")} aria-label={T("访问令牌", "Access token")} />
    <input type="text" autoComplete="off" value={user} onChange={(e) => setUser(e.target.value)} placeholder={T("用户名（多数网站不用填）", "User name (most hosts need none)")} aria-label={T("用户名", "User name")} /></div>
    <p className="h">{T("只保存在运行 BrainSwat 的电脑上，之后不再显示。", "Kept only on the computer that runs BrainSwat and never shown again.")}</p>
    <div className="acts"><button type="button" disabled={busy || !token.trim() || (!url && !host.trim())} onClick={() => void act(async () => {
      await api("/api/live/git-credentials", "PUT", { ...(url ? { url } : { host: host.trim() }), token: token.trim(), ...(user.trim() ? { username: user.trim() } : {}) });
      setToken(""); setHost(""); setUser("");
      onSaved();
    })}>{T("保存令牌", "Save the token")}</button></div></div>;
}

function Tokens() {
  const { data, error, read } = useRead<{ hosts: { host: string; updated_at?: string }[] }>("/api/live/git-credentials");
  const [adding, setAdding] = useState(false);
  const { busy, act } = useAct();
  return <>
    {error && <p className="err">{error}</p>}
    <p className="h">{T("用来打开 GitLab、Gitea 等网站上的私有仓库。", "For private repositories on GitLab, Gitea and other hosts.")}</p>
    {data?.hosts.map((h) => <div className="t" key={h.host}>{h.host}<span><button className="link" disabled={busy} onClick={async () => {
      if (await sure({ title: T(`删除 ${h.host} 的令牌？`, `Delete the token for ${h.host}?`), act: T("删除", "Delete"), danger: true })) void act(async () => { await api(`/api/live/git-credentials/${q(h.host)}`, "DELETE"); await read(); });
    }}>{T("删除", "Delete")}</button></span></div>)}
    {adding ? <TokenForm onSaved={() => { setAdding(false); void read(); }} /> : <div className="acts"><button onClick={() => setAdding(true)}>{T("添加令牌", "Add a token")}</button></div>}
  </>;
}

/* ---------------- phone ---------------- */

type Qr = { addData: (text: string) => void; make: () => void; getModuleCount: () => number; isDark: (row: number, col: number) => boolean };
declare global { interface Window { qrcode?: (type: number, level: string) => Qr } }

function useQr(text: string | null): { path: string; size: number } | null {
  const [ready, setReady] = useState(Boolean(window.qrcode));
  useEffect(() => {
    if (window.qrcode) return;
    const script = Object.assign(document.createElement("script"), { src: "/js/vendor-qrcode.js", onload: () => setReady(true) });
    document.head.append(script);
  }, []);
  if (!text || !ready || !window.qrcode) return null;
  const code = window.qrcode(0, "M");
  code.addData(text);
  code.make();
  const size = code.getModuleCount();
  let path = "";
  for (let y = 0; y < size; y += 1) for (let x = 0; x < size; x += 1) if (code.isDark(y, x)) path += `M${x} ${y}h1v1h-1z`;
  return { path, size };
}

function PhoneLogin() {
  const [code, setCode] = useState<{ code_id: string; url: string; expires_at: number; base_is_loopback: boolean } | null>(null);
  const [state, setState] = useState<"idle" | "waiting" | "used" | "expired" | "local">("idle");
  const { busy, act } = useAct();
  const qr = useQr(state === "waiting" && code ? code.url : null);
  useEffect(() => {
    if (state !== "waiting" || !code) return;
    const timer = setInterval(() => void api<{ status: string }>(`/api/live/mobile-login/${q(code.code_id)}`).then((r) => {
      if (r.status !== "pending") setState(r.status === "used" ? "used" : "expired");
    }, () => undefined), 2000);
    return () => clearInterval(timer);
  }, [state, code]);
  const make = () => void act(async () => {
    try {
      const made = await api<{ code_id: string; url: string; expires_at: number; base_is_loopback: boolean }>("/api/live/mobile-login", "POST");
      setCode({ ...made, url: made.url.replace("/?login_code=", "/app/?login_code=") });
      setState("waiting");
    } catch (err) {
      if ((err as { status?: number }).status !== 409) throw err;
      setState("local");
    }
  });
  if (state === "waiting" && code?.base_is_loopback) return <p className="h">{T("这个页面是用只在这台电脑上有效的地址打开的。换成手机能连到的地址打开它，再显示二维码。", "This page was opened at an address that works on this computer only. Open it at one your phone can reach, then show the QR code.")}</p>;
  if (state === "local") return <LetIn says={T("现在只有这台电脑能打开这个页面。", "Only this computer can open this page now.")}
    application={T("Windows 应用只在这台电脑上打开，手机连不上。要在手机上用，请改用命令行安装的 BrainSwat。", "The Windows application opens on this computer only; a phone cannot reach it. To use a phone, install BrainSwat from the command line instead.")} />;
  if (state === "waiting") return <>
    {qr && <svg className="qr" viewBox={`-3 -3 ${qr.size + 6} ${qr.size + 6}`} role="img" aria-label={T("登录二维码", "Sign-in QR code")} shapeRendering="crispEdges"><rect x="-3" y="-3" width="100%" height="100%" fill="#fff" /><path d={qr.path} fill="#000" /></svg>}
    <p className="h">{T(`用手机相机扫。只能用一次，${clock(new Date(code!.expires_at * 1000).toISOString())} 前有效。`, `Scan it with your phone's camera. It works once, until ${clock(new Date(code!.expires_at * 1000).toISOString())}.`)}</p></>;
  return <>
    {state === "used" && <div className="st ok"><i /><span>{T("手机已登录。", "The phone is signed in.")}</span></div>}
    {state === "expired" && <p className="h">{T("二维码过期了。", "The code has expired.")}</p>}
    {state === "idle" && <p className="h">{T("在手机上看进度、批准改动。", "Follow the work and approve changes from your phone.")}</p>}
    <div className="acts"><button disabled={busy} onClick={make}>{state === "idle" ? T("显示二维码", "Show the QR code") : T("再生成一个", "Make another")}</button></div></>;
}

export interface Integration {
  id: string; enabled: boolean;
  status: { state: string; provider?: string; message?: string | null; reason?: string | null;
    install?: { step?: string; percent?: number | null; own_copy?: boolean; version?: string; chinese_font?: boolean; download_bytes?: number; folder?: string } };
}
export const useIntegrations = () => useRead<{ integrations: Integration[] }>("/api/live/integrations");

const APPS: Record<string, { name: [string, string]; hint: [string, string]; secret?: boolean }> = {
  feishu: { name: ["飞书", "Feishu / Lark"], secret: true, hint: ["群设置 → 群机器人 → 自定义机器人，复制 Webhook 地址。要填关键词时填 BrainSwat。", "Group settings → Bots → Custom bot, then copy the webhook address. If it asks for a keyword, use BrainSwat."] },
  dingtalk: { name: ["钉钉", "DingTalk"], secret: true, hint: ["群设置 → 机器人 → 自定义，复制 Webhook 地址。要填关键词时填 BrainSwat。", "Group settings → Bots → Custom, then copy the webhook address. If it asks for a keyword, use BrainSwat."] },
  wecom: { name: ["企业微信", "WeCom"], hint: ["群聊 → 添加群机器人，复制 Webhook 地址。", "Group chat → Add group bot, then copy the webhook address."] },
  telegram: { name: ["Telegram", "Telegram"], hint: ["填 https://api.telegram.org/bot<令牌>/sendMessage?chat_id=<聊天 ID>", "Enter https://api.telegram.org/bot<token>/sendMessage?chat_id=<chat ID>"] },
  generic_json: { name: ["自己的服务", "Your own service"], hint: ["会收到 POST 请求，内容是 title、text、lines、url。", "It receives a POST with title, text, lines and url."] },
};

function PhoneNotify() {
  const { data, error, read } = useIntegrations();
  const [app, setApp] = useState("feishu");
  const [open, setOpen] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  const { busy, act } = useAct();
  const say = useSay();
  const item = data?.integrations.find((i) => i.id === "phone_notify");
  if (error) return <p className="err">{error}</p>;
  if (!item) return <p className="h">{T("正在读取…", "Loading…")}</p>;
  const send = (action: string, body: unknown = {}) => act(async () => { await api(`/api/live/integrations/phone_notify/${action}`, "POST", body).finally(read); if (action !== "remove") say(T("测试消息已发出，去手机上看一眼", "Test message sent. Check your phone")); });
  const about = <p className="h">{T("有事等你、一批任务做完，或规划者停下时发一条。只写项目名和任务标题，不含代码。", "Sent when something waits for you, a batch finishes or the orchestrator stops. It names projects and tasks and holds no code.")}</p>;
  if (item.status.state === "connected" || item.status.state === "error") return <>
    <label className="o"><input type="checkbox" checked={item.enabled} disabled={busy} onChange={() => void act(async () => { await api("/api/live/integrations/phone_notify/enabled", "POST", { enabled: !item.enabled }); await read(); })} />
      <span>{T(`发到${APPS[item.status.provider ?? ""]?.name[0] ?? "手机"}`, `Send to ${APPS[item.status.provider ?? ""]?.name[1] ?? "the phone"}`)}</span></label>
    {item.status.state === "error" && <p className="err">{T("上一条没有发出去：", "The last message was not delivered: ")}{item.status.message ?? item.status.reason}</p>}
    {about}
    <div className="acts"><button disabled={busy} onClick={() => void send("test")}>{T("发一条测试", "Send a test")}</button>
      <button disabled={busy} onClick={async () => { if (await sure({ title: T("移除这个地址？", "Remove this address?"), text: T("之后不再发通知。", "No more messages will be sent."), act: T("移除", "Remove"), danger: true })) void send("remove"); }}>{T("移除", "Remove")}</button></div></>;
  if (!open) return <>{about}<div className="acts"><button onClick={() => setOpen(true)}>{T("设置通知", "Set up messages")}</button></div></>;
  const kind = APPS[app]!;
  return <form ref={form} className="fields" onSubmit={(e) => { e.preventDefault(); const f = new FormData(e.currentTarget);
    if (!/^https?:\/\/\S+$/.test(String(f.get("url")).trim())) { say(T("地址不对，要填对方给你的完整地址", "That is not an address. Enter the full one the service gave you")); return; }
    void send("save", { provider: app, url: f.get("url"), secret: f.get("secret") ?? "" }); }}>
    <Select value={app} onChange={(e) => setApp(e.target.value)} aria-label={T("发到哪里", "Send to")}>{Object.entries(APPS).map(([id, a]) => <option key={id} value={id}>{T(...a.name)}</option>)}</Select>
    <input name="url" type="password" autoComplete="off" required placeholder={T("机器人地址", "Bot address")} aria-label={T("机器人地址", "Bot address")} />
    <p className="h">{T(...kind.hint)}</p>
    {kind.secret && <input name="secret" type="password" autoComplete="off" placeholder={T("签名密钥（开了签名校验才填）", "Signing secret (only if the bot checks signatures)")} aria-label={T("签名密钥", "Signing secret")} />}
    <div className="acts"><button className="pri" disabled={busy}>{T("发一条测试并保存", "Send a test and save")}</button><button type="button" className="ghost" onClick={() => setOpen(false)}>{T("取消", "Cancel")}</button></div>
  </form>;
}

/* ---------------- Office files ---------------- */

const STEPS: Record<string, [string, string]> = {
  download: ["正在下载", "Downloading"], unpack: ["正在解包", "Unpacking"], libraries: ["正在准备系统库", "Getting system libraries"], check: ["正在试转换", "Converting a test document"],
};

export function Office({ onReady }: { onReady?: () => void }) {
  const { data, error, read } = useIntegrations();
  const { busy, act } = useAct();
  const item = data?.integrations.find((i) => i.id === "libreoffice");
  const state = item?.status.state;
  const install = item?.status.install ?? {};
  const was = useRef<string | undefined>(undefined);
  useEffect(() => {
    if (state === "connected" && was.current && was.current !== "connected") onReady?.();
    was.current = state;
    if (state !== "connecting") return;
    const timer = setInterval(() => void read(), 1500);
    return () => clearInterval(timer);
  }, [state, read]);
  const run = (action: string) => void act(async () => {
    if (action === "install" && item?.enabled === false) await api("/api/live/integrations/libreoffice/enabled", "POST", { enabled: true });
    await api(`/api/live/integrations/libreoffice/${action}`, "POST").finally(read);
  });
  if (error) return <p className="err">{error}</p>;
  if (!item) return <p className="h">{T("正在读取…", "Loading…")}</p>;
  if (state === "connecting") return <><div className="st run"><i /><span>{T(...(STEPS[install.step ?? ""] ?? STEPS.check!))}{install.step === "download" && install.percent != null ? ` ${install.percent}%` : ""}</span></div>
    <div className="acts"><button disabled={busy} onClick={() => run("cancel")}>{T("取消", "Cancel")}</button></div></>;
  if (state === "connected" && item.enabled) return <><div className="st ok"><i /><span>{install.own_copy ? T(`LibreOffice ${install.version ?? ""} 已装好`, `LibreOffice ${install.version ?? ""} is installed`) : T("正在用这台电脑上的 LibreOffice", "Using the LibreOffice on this computer")}</span></div>
    {install.chinese_font === false && <p className="h">{T("这台电脑没有中文字体，文档里的中文会显示成方块。", "This computer has no Chinese font, so Chinese text shows as boxes.")}</p>}
    <div className="acts"><button disabled={busy} onClick={async () => { if (await sure({ title: T("不再预览 Office 文件？", "Stop previewing Office files?"), text: T("BrainSwat 装的 LibreOffice 会被删除。", "The LibreOffice that BrainSwat installed is deleted."), act: T("移除", "Remove"), danger: true })) run("remove"); }}>{T("移除", "Remove")}</button></div></>;
  const mb = install.download_bytes ? Math.round(install.download_bytes / 1048576) : 0;
  return <>{item.status.reason && <p className="err">{item.status.message ?? item.status.reason}</p>}
    <p className="h">{T("在 BrainSwat 里直接看 Word、Excel、PowerPoint 文件。文件只在运行 BrainSwat 的电脑上转换，不会上传。", "Look at Word, Excel and PowerPoint files in BrainSwat. They are converted on the computer that runs BrainSwat and never uploaded.")}
      {mb > 0 && T(` 需要下载 ${mb} MB，装好约占 750 MB。`, ` Downloads ${mb} MB; takes about 750 MB once installed.`)}</p>
    <div className="acts"><button disabled={busy} onClick={() => run("install")}>{mb ? T("下载并安装 LibreOffice", "Download and install LibreOffice") : T("使用已装好的 LibreOffice", "Use the installed LibreOffice")}</button></div></>;
}

const Part = ({ title, head, children }: { title: string; head?: RefObject<HTMLHeadingElement | null>; children: ReactNode }) => <section><h3 ref={head} tabIndex={head && -1}>{title}</h3>{children}</section>;

/** `at`: the part to open on. `tick`, `nodes` and `onMachines` are there where a project is on screen. */
export function Connections({ onClose, at, tick, nodes, onMachines }: { onClose: () => void; at?: "tailscale"; tick?: number; nodes?: MachineNode[]; onMachines?: () => void }) {
  const github = useGitHub();
  const tailnet = useTailnet(tick);
  const head = useRef<HTMLHeadingElement>(null);
  const drawn = Boolean((github.status || github.error) && (tailnet.doc || tailnet.error)); // before that, what stands above it still grows
  useEffect(() => { if (at && drawn) { head.current?.scrollIntoView({ block: "start" }); head.current?.focus({ preventScroll: true }); } }, [at, drawn]);
  return <Dialog title={T("连接", "Connections")} onClose={onClose}>
    <Part title="GitHub"><GitHub {...github} /></Part>
    <Part title="Tailscale" head={head}><Tailscale net={tailnet} nodes={nodes} onMachines={onMachines} /></Part>
    <Part title={T("其他 Git 网站", "Other Git hosts")}><Tokens /></Part>
    <Part title={T("用手机打开", "Open on your phone")}><PhoneLogin /></Part>
    <Part title={T("手机通知", "Phone messages")}><PhoneNotify /></Part>
    <Part title={T("Office 文件预览", "Office file preview")}><Office /></Part>
  </Dialog>;
}
