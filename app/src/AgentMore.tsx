// The parts of an agent's settings with rules of their own: its model, the name of its account, its built-in prompt.
import { useEffect, useState, type ReactNode } from "react";
import type { Desk } from "./Actions";
import { api } from "./api";
import { T } from "./i18n";
import { modelName } from "./model";
import type { Readings, Reading } from "./readings";
import type { Entity, Worker } from "./types";
import { Dialog, Icon, useAct, useSay } from "./ui";
import { canvasOf, editState } from "./workspace";
import { sure, Select } from "./controls";

/** A heading with a small button that reads the value again. */
export function ReadAgain({ what, label, readings, children }: { what: Reading; label: string; readings: Readings; children: ReactNode }) {
  const busy = readings.busy(what);
  return <div className="readhead"><h4>{children}</h4>{readings.can.includes(what) && <button type="button" className={`ghost${busy ? " busy" : ""}`} disabled={busy} title={label} aria-label={label} onClick={() => readings.again(what)}>
    <Icon name="renew" size={14} />{busy && T("正在读…", "Reading…")}</button>}</div>;
}

const OWN = "\0own";

/** Which entries the model list gets. A name of one's own is offered where the server takes it: no list, or one that is only examples. */
export function modelChoice(model: string, worker: Worker | undefined): { list: string[]; own: boolean; unlisted: boolean } {
  const list = [...new Set(worker?.available_models ?? [])];
  return { list, own: !list.length || worker?.models_exhaustive === false, unlisted: Boolean(model) && !list.includes(model) };
}

export function ModelSetting({ model, worker, readings, onSave }: { model: string; worker?: Worker; readings: Readings; onSave: (model: string) => void }) {
  const [typed, setTyped] = useState<string | null>(null); // null: nothing is being typed
  useEffect(() => setTyped(null), [model]);
  const { list, own, unlisted } = modelChoice(model, worker);
  const custom = own && (typed !== null || unlisted);
  const text = typed ?? (unlisted ? model : "");
  const preset = worker?.default_model;
  const again = readings.can.includes("models") && <button type="button" className={`ghost only${readings.busy("models") ? " busy" : ""}`} disabled={readings.busy("models")} title={T("重新读模型列表", "Read the models again")} aria-label={T("重新读模型列表", "Read the models again")} onClick={() => readings.again("models")}><Icon name="renew" size={14} /></button>;
  return <>
    <div className="setrow still modelrow"><label htmlFor="model">{T("模型", "Model")}</label><span>{again}<Select id="model" value={custom ? OWN : model} onChange={(e) => {
      if (e.target.value === OWN) return setTyped(text);
      setTyped(null);
      if (e.target.value !== model) onSave(e.target.value);
    }}>
      <option value="">{preset ? T(`默认（${modelName(preset)}）`, `Default (${modelName(preset)})`) : T("默认", "Default")}</option>
      {list.map((m) => <option key={m} value={m}>{modelName(m)}</option>)}
      {unlisted && !own && <option value={model}>{T(`${modelName(model)}（不在它的列表里）`, `${modelName(model)} (not in its list)`)}</option>}
      {own && <option value={OWN}>{T("自己填", "Enter a name")}</option>}</Select></span></div>
    {custom && <form onSubmit={(e) => { e.preventDefault(); if (text.trim() && text.trim() !== model) onSave(text.trim()); }}>
      <input type="text" className="mono own" value={text} autoFocus={typed !== null} spellCheck={false} autoCapitalize="none" placeholder="deepseek-chat" aria-label={T("模型名", "Model name")} onChange={(e) => setTyped(e.target.value)} />
      <p className="h">{unlisted && typed === null && list.length > 0 && T("这个名字不在它给出的列表里。", "This name is not in the list it gave. ")}{T("照服务商写的名字填，填错了任务会失败。", "Use the name exactly as the provider writes it; with a wrong one, tasks fail.")}</p>
      {text.trim() !== "" && text.trim() !== model && <div className="acts"><button>{T("保存", "Save")}</button></div>}</form>}
    {!list.length && <p className="h">{worker?.models_detail ? T(`没读到模型列表：${worker.models_detail}`, `The model list could not be read: ${worker.models_detail}`) : T("它没有给出模型列表。可以用默认的，或自己填。", "It gave no list of models. Use its default or enter a name.")}</p>}
  </>;
}

export const LABEL = /^[\p{L}\p{N}_ .-]{0,64}$/u;

function AccountName({ label, onSave }: { label: string; onSave: (label: string) => void }) {
  const [text, setText] = useState(label);
  useEffect(() => setText(label), [label]);
  const next = text.trim();
  return <form onSubmit={(e) => { e.preventDefault(); if (LABEL.test(next)) onSave(next); }}>
    <label className="lbl">{T("账号叫什么", "Name of its account")}<input type="text" maxLength={64} value={text} onChange={(e) => setText(e.target.value)} placeholder={T("例如：工作、个人", "For example: work, personal")} /></label>
    <p className="h">{T("同一种工具登录了几个账号时用。同一个账号的 Agent 填同样的名字，额度用完时不会改派给它们。只是个标记，不会读取登录信息。", "For several accounts of the same tool. Give agents on one account the same name; when its quota runs out, tasks are not moved between them. It is only a note; no sign-in data is read.")}</p>
    {!LABEL.test(next) && <p className="err" role="alert">{T("只能用文字、数字、空格、点、下划线和连字符。", "Only letters, digits, spaces, dots, underscores and hyphens.")}</p>}
    {next !== label && LABEL.test(next) && <div className="acts"><button>{T("保存", "Save")}</button></div>}</form>;
}

/* ---------------- the built-in prompt ---------------- */

const LIMIT = 8000;
const plain = (text: string) => text.replace(/\r\n?/g, "\n").trim();

/** What is stored for an edited prompt: nothing when it says what the default says, so that it follows updates again. */
export const promptToStore = (text: string, standard: string): string => (plain(text) === plain(standard) ? "" : plain(text));

interface Preview { role: string; compiled_markdown: string }

function PromptDialog({ agent, desk, onClose }: { agent: Entity; desk: Desk; onClose: () => void }) {
  const { busy, act } = useAct();
  const say = useSay();
  const [view, setView] = useState<"edit" | "whole">("edit");
  const [draft, setDraft] = useState<string | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [error, setError] = useState("");
  const canvas = canvasOf(desk.ws.state, desk.projectId)!.id;
  const load = () => api<{ previews: Preview[] }>("/api/prompts/preview", "POST", { canvas_id: canvas, agent_ids: [agent.id] })
    .then((r) => { setPreview(r.previews[0] ?? null); setError(""); }, (err: Error) => setError(err.message));
  useEffect(() => { void load(); }, []);
  const { default_agent_prompts: defaults } = desk.ws.state._computed as { default_agent_prompts?: Record<string, Record<string, string>> };
  const presets = defaults?.[preview?.role ?? ""] ?? {};
  const standard = presets[agent.provider?.type ?? ""] ?? presets["*"] ?? "";
  const saved = agent.base_prompt?.trim() ? agent.base_prompt : "";
  const text = draft ?? (saved || standard);
  const next = text.trim() ? promptToStore(text, standard) : "";
  const changed = draft !== null && next !== plain(saved);
  const close = async () => { if (!changed || await sure({ title: T("丢掉没保存的改动？", "Discard your changes?"), text: T("改写的内容还没保存，关掉就没了。", "What you wrote is not saved and will be lost."), act: T("丢掉", "Discard"), danger: true })) onClose(); };
  const store = (value: string, done: string) => void act(async () => {
    await editState((s) => { const a = s.inventory.agents!.find((x) => x.id === agent.id); if (a) a.base_prompt = value; });
    await desk.refresh();
    await load();
    setDraft(null);
    say(done);
  });
  // A task carries at most this much of it (the planner gets all of its own).
  const whole = (preview?.compiled_markdown ?? "").trim();
  const cut = preview?.role !== "brain" && whole.length > LIMIT;
  return <Dialog title={T(`${agent.name} 的内置提示词`, `Built-in prompt of ${agent.name}`)} onClose={close} wide>
    <p className="h">{T("改写以后，它不再随版本更新，并且对用到这个 Agent 的所有项目生效。只想补充这个项目的要求，用设置里的「给它的说明」。", "A rewritten prompt no longer follows updates, and it applies to every project that uses this agent. To add something for this project only, use “Instructions for it” in its settings.")}</p>
    <div className="seg"><button type="button" aria-pressed={view === "edit"} onClick={() => setView("edit")}>{T("改写", "Edit")}</button>
      <button type="button" aria-pressed={view === "whole"} onClick={() => setView("whole")}>{T("它收到的全文", "All it receives")}</button></div>
    {error ? <p className="err" role="alert">{error}</p> : !preview ? <p className="h">{T("正在读…", "Reading…")}</p> : view === "edit" ? <>
      <p className="h">{saved ? T("现在用的是改写过的。", "It uses a rewritten prompt now.") : T("现在用的是默认的。", "It uses the default now.")}</p>
      <textarea className="mono prompt" value={text} disabled={busy} maxLength={LIMIT} spellCheck={false} aria-label={T("内置提示词", "Built-in prompt")} onChange={(e) => setDraft(e.target.value)} />
      <p className="h">{T(`${text.length} / ${LIMIT} 字`, `${text.length} of ${LIMIT} characters`)}</p>
      <div className="acts"><button className="pri" disabled={busy || !changed} onClick={() => store(next, next ? T("已保存，之后的工作按它来", "Saved; it applies to work from now on") : T("和默认的一样，已恢复默认", "Same as the default, so the default is used"))}>{T("保存", "Save")}</button>
        {(saved || changed) && <button disabled={busy} onClick={async () => {
          if (!saved) return setDraft(null);
          if (await sure({ title: T("恢复默认提示词？", "Restore the default prompt?"), text: T("改写的内容会丢掉。", "What was rewritten will be lost."), act: T("恢复默认", "Restore default"), danger: true })) store("", T("已恢复默认", "Default restored"));
        }}>{T("恢复默认", "Restore default")}</button>}</div></>
      : <>{changed && <p className="h">{T("这是已保存的版本，还不含刚才的改动。", "This is the saved version, without your changes.")}</p>}
        <p className="h">{preview.role === "brain" ? T("它规划时先读到这些，再读对话和任务。", "It reads this first when it plans, then the conversation and the tasks.") : T("每个任务都会带上这些，任务要求另外给它。", "Every task carries this; what the task asks for comes separately.")}
          {cut && T(` 太长了，只有前 ${LIMIT} 字会发给它。`, ` It is too long: only the first ${LIMIT} characters are sent.`)}</p>
        <pre className="plain whole" tabIndex={0}>{cut ? whole.slice(0, LIMIT) : whole}</pre></>}
  </Dialog>;
}

export function AgentAdvanced({ agent, desk, label, onLabel }: { agent: Entity; desk: Desk; label?: string; onLabel?: (label: string) => void }) {
  const [open, setOpen] = useState(false);
  return <details><summary>{T("高级", "Advanced")}</summary>
    <div className="lbl">{T("内置提示词", "Built-in prompt")}</div>
    <p className="h">{agent.base_prompt?.trim() ? T("你改写过，不再随版本更新。", "You rewrote it; it no longer follows updates.") : T("用默认的，随版本更新。", "The default, which follows updates.")}</p>
    <div className="acts"><button type="button" onClick={() => setOpen(true)}>{T("查看或改写…", "View or rewrite…")}</button></div>
    {onLabel && <AccountName label={label ?? ""} onSave={onLabel} />}
    {open && <PromptDialog agent={agent} desk={desk} onClose={() => setOpen(false)} />}
  </details>;
}
