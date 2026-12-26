// The workbench on a phone over Tailscale (F88): adding and removing phones, under Connections on the computer; and what a
// removed phone shows.
import { useEffect, useState } from "react";
import { api, q } from "./api";
import { sure } from "./controls";
import { Logo } from "./Side";
import { T, clock } from "./i18n";
import { phonesText, removeQuestion } from "./phoneText";
import type { useTailnet } from "./Tailnet";
import { useAct } from "./ui";
import { QrCode } from "./QrCode";

interface Code { code_id: string; url: string; expires_at: number }

/** The code to scan, until a phone has used it or five minutes are over. */
function AddPhone({ onDone }: { onDone: () => void }) {
  const [code, setCode] = useState<Code | null>(null);
  const [state, setState] = useState<"idle" | "waiting" | "used" | "over">("idle");
  const { busy, act } = useAct();
  useEffect(() => {
    if (state !== "waiting" || !code) return;
    const timer = setInterval(() => void api<{ status: string }>(`/api/live/tailnet/phones/code/${q(code.code_id)}`).then((r) => {
      if (r.status === "pending") return;
      setState(r.status === "used" ? "used" : "over");
      onDone();
    }, () => undefined), 2000);
    return () => clearInterval(timer);
  }, [state, code]);
  const make = () => void act(async () => { setCode(await api<Code>("/api/live/tailnet/phones/code", "POST")); setState("waiting"); });
  if (state === "waiting" && code) return <><QrCode text={code.url} label={T("添加手机的二维码", "Code to add a phone")} />
    <p className="h">{T(`用手机相机扫。只能用一次，${clock(new Date(code.expires_at * 1000).toISOString())} 前有效。别让别人扫。`, `Scan it with your phone's camera. It works once, until ${clock(new Date(code.expires_at * 1000).toISOString())}. Let nobody else scan it.`)}</p></>;
  return <>
    {state === "used" && <div className="st ok" role="status"><i /><span>{T("手机已添加", "The phone was added")}</span></div>}
    {state === "over" && <p className="h">{T("二维码过期了。", "The code has expired.")}</p>}
    <div className="acts"><button disabled={busy} onClick={make}>{state === "over" ? T("再生成一个", "Make another") : T("添加手机", "Add a phone")}</button></div></>;
}

export function Phones({ net: { doc, error, send, read } }: { net: ReturnType<typeof useTailnet> }) {
  const { busy, act } = useAct();
  if (!doc) return error ? <p className="err">{error}</p> : <p className="h">{T("正在读取…", "Loading…")}</p>;
  const { phones } = doc;
  const say = phonesText(doc);
  const go = (path: string, body?: unknown) => void act(() => send(path, body));
  return <>
    <p className="h">{T("在手机上看进展、发消息、批准和交付。只走你自己的 Tailscale，不经过别的服务器。", "Follow the work, send messages, approve and deliver from your phone. It goes over your own Tailscale and through no other server.")}</p>
    <ol className="h">
      <li>{T("在手机的应用商店（App Store 或 Google Play）里装 Tailscale。", "Install Tailscale on the phone, from the App Store or Google Play.")}</li>
      <li>{doc.tailscale.account ? T(`打开它，用和这台电脑一样的账号登录：${doc.tailscale.account}。`, `Open it and sign in with the account of this computer: ${doc.tailscale.account}.`) : T("打开它，用和这台电脑一样的账号登录。", "Open it and sign in with the same account as this computer.")}</li>
      <li>{T("在这里点「添加手机」，用手机相机扫码。", "Press “Add a phone” here and scan the code with the phone's camera.")}</li></ol>
    {say && <><div className={`st ${say.tone}`} role="status"><i /><span>{say.text}</span></div>{say.todo && <p className="h">{say.todo}</p>}
      {say.allow && <div className="acts"><button disabled={busy} onClick={() => go("allow")}>{T("允许手机连上", "Let phones connect")}</button></div>}</>}
    {phones.enabled && phones.entrance.state === "on" && <AddPhone onDone={() => void read()} />}
    {phones.list.map((phone) => <div className="t tool pc" key={phone.id}><div><b>{phone.name}</b><small>{phone.last_seen_at ? T(`上次使用 ${clock(phone.last_seen_at)}`, `Last used ${clock(phone.last_seen_at)}`) : T("还没有用过", "Not used yet")}</small></div>
      <button className="s" disabled={busy} aria-label={T(`移除 ${phone.name}`, `Remove ${phone.name}`)} onClick={async () => { if (await sure(removeQuestion(phone.name))) void act(async () => { await api(`/api/live/tailnet/phones/${q(phone.id)}`, "DELETE").finally(read); }); }}>{T("移除", "Remove")}</button></div>)}
    <p className="h">{T("谁拿着这部没锁屏的手机，就能让你的 Agent 干活。手机丢了，在这里移除它。", "Somebody who holds this unlocked phone can have your agents work. If you lose it, remove it here.")}</p>
    <div className="acts">{phones.enabled ? <button className="ghost" disabled={busy} onClick={() => go("phones/enable", { enabled: false })}>{T("停用", "Switch off")}</button>
      : <button disabled={busy || !["online", "offline"].includes(doc.tailscale.state)} onClick={() => go("phones/enable", { enabled: true })}>{T("启用", "Switch on")}</button>}</div>
  </>;
}

/** In the place of the page, so that nothing of the work stays on the phone's screen. */
export const Removed = () => <main className="bare"><div className="welcome"><Logo /><h1>{T("这部手机已经不能用了", "This phone can no longer be used")}</h1>
  <p>{T("它在电脑上被移除了，或者超过 90 天要重新添加。", "It was removed on the computer, or 90 days are over and it has to be added again.")}</p>
  <p>{T("要再用：在电脑上打开「连接 → 用手机打开」，点「添加手机」，再扫一次码。", "To use it again, open Connections → Open on your phone on the computer, press “Add a phone” and scan the new code.")}</p></div></main>;
