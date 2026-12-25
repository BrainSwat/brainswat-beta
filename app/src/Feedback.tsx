import { useState } from "react";
import { recentErrors, useRead } from "./api";
import { T } from "./i18n";
import type { Workspace } from "./workspace";
import { Dialog, useCopy } from "./ui";

/** Say what went wrong in one box. Nothing is sent from here: the person copies the text, saves the file or opens GitHub. */
export function Feedback({ ws, onClose }: { ws: Workspace | null; onClose: () => void }) {
  const { data } = useRead<{ version: string; build: string | null; system: string; new_issue_url: string }>("/api/live/about");
  const copy = useCopy();
  const [note, setNote] = useState("");
  const [facts, setFacts] = useState<string | null>(null); // edited by hand, or as found
  const version = data ? (data.build ? `${data.version} (${data.build.slice(0, 8)})` : data.version) : "";
  const found = [
    `BrainSwat ${version} · ${data?.system ?? ""}`,
    navigator.userAgent.replace(/^Mozilla\/5\.0 /, ""),
    ...(ws?.nodes ?? []).flatMap((n) => [
      T(`${n.is_embedded ? "这台电脑" : "另一台电脑"}：${n.node_status === "ONLINE" ? "在线" : "离线"}`, `${n.is_embedded ? "This computer" : "Another computer"}: ${n.node_status.toLowerCase()}`),
      ...n.discovered_tools.filter((t) => t.executor_type !== "mock").map((t) => `- ${t.name} ${t.available ? t.version ?? "" : T("没有找到", "not found")}${t.login_state === "logged_out" ? T("，未登录", ", signed out") : ""}`),
    ]),
    ...(recentErrors.length ? [T("最近的错误：", "Recent errors:"), ...recentErrors.map((e) => `- ${e}`)] : []),
  ].join("\n");
  const shown = facts ?? found;
  const all = `${note.trim()}\n\n${shown}`;
  const issue = data && `${data.new_issue_url}?${new URLSearchParams({ template: "bug.yml", what: note.trim(), version, system: data.system })}`;
  return <Dialog title={T("反馈问题", "Report a problem")} onClose={onClose}>
    <form onSubmit={(e) => { e.preventDefault(); void copy(all, T("已复制，粘贴发给我们就行", "Copied. Paste it into a message to us")); }}>
      <textarea rows={4} autoFocus value={note} onChange={(e) => setNote(e.target.value)} aria-label={T("哪里不对", "What went wrong")} placeholder={T("哪里不对，或者哪里难用？一句话也行。", "What went wrong, or what was hard? One line is fine.")} />
      <details><summary>{T("会附上的信息，可以改", "What is added, which you can edit")}</summary><textarea className="mono" rows={9} value={shown} onChange={(e) => setFacts(e.target.value)} aria-label={T("会附上的信息", "What is added")} /></details>
      <div className="acts"><button className="pri" disabled={!note.trim()}>{T("复制反馈", "Copy the report")}</button>
        <a className="btn" href="/api/live/diagnostics" download>{T("下载诊断文件", "Download diagnostics")}</a>
        {issue && <a className="btn" href={issue} target="_blank" rel="noreferrer">{T("去 GitHub 提交", "Open on GitHub")}</a>}</div>
      <p className="h">{T("复制后发到群里或发给我们。诊断文件里没有代码和口令。GitHub 上的内容是公开的。", "Then paste it to us. The diagnostics file holds no code and no tokens. What you post on GitHub is public.")}</p>
    </form></Dialog>;
}
