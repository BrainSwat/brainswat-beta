// Which agent uses which skill, a page of its own. A box that can be ticked decides what an agent is handed; one that
// cannot be changed says what the agents find by themselves.
import { Suspense, lazy, useEffect, useRef, useState, type ReactNode } from "react";
import { markOf, type Desk } from "./Actions";
import { AgentMark } from "./Agent";
import { api, q, useRead } from "./api";
import { Dialog, Menu, Tip } from "./controls";
import { Folders } from "./Folders";
import { T } from "./i18n";
import { Icon } from "./icons";
import { ChooseFolder } from "./OpenFolder";
import { Safe } from "./Safe";
import { cameFrom, fixedWord, whyNot, reasons } from "./skillText";
import { storedTheme } from "./Theme";
import type { AddedSkill, FoundSkill, SkillAgent, SkillChange, SkillContent, SkillFile, SkillsOverview } from "./types";
import { useAct, useSay } from "./ui";

const TwoFiles = lazy(() => import("./TwoFiles"));
type Looked = { folder: string; error: string } | (SkillContent & { error?: undefined });
type Start = "git" | "folder" | { kind: "home" | "project"; place: string };
const keyOf = (s: FoundSkill) => `${s.kind}:${s.place}`;

/** Every file of a skill, as text only: it was written by somebody else. */
function SkillFiles({ files, unfold }: { files: SkillFile[]; /** Before it is added: the words and the scripts lie open. */ unfold?: boolean }) {
  return <div className="skillfiles">{files.map((f) => <details key={f.path} open={unfold && (f.script || f.path === "SKILL.md") && files.length < 8}>
    <summary><Icon name={f.script ? "code" : "file"} size={14} /><span>{f.path}</span>{f.script && <em>{T("脚本", "script")}</em>}</summary>
    {f.text === null ? <p className="h">{T(`不是文字，这里看不了（${Math.ceil(f.size / 1024)} KB）`, `Not text, so it cannot be shown here (${Math.ceil(f.size / 1024)} KB)`)}</p> : <pre>{f.text}</pre>}
    {f.cut && <p className="h">{T("太长，只显示了开头", "Too long: only the beginning is shown")}</p>}</details>)}</div>;
}
const LeftOut = ({ of }: { of: string[] }) => (of.length ? <p className="h">{T(`交给 Agent 的那一份不带：${of.join("、")}。它们会改变 Agent 的权限或行为。`, `The copy an agent gets comes without: ${of.join(", ")}. These would change what the agent may do.`)}</p> : null);

/** The opened row: what is in it. One the agents find by themselves is read when it is opened. */
function Inside({ url, skill, children }: { url: string; skill: AddedSkill | FoundSkill; children: ReactNode }) {
  const [content, setContent] = useState<SkillContent | null>(null), [error, setError] = useState("");
  const from = "hash" in skill ? skill.hash : skill.place;
  useEffect(() => {
    let here = true;
    const read = async () => {
      const hash = "hash" in skill ? skill.hash : (await api<{ skills: Looked[] }>(`${url}/look`, "POST", { kind: skill.kind, place: skill.place })).skills.flatMap((s) => (s.error === undefined ? [s.hash] : []))[0];
      const found = hash && await api<SkillContent>(`${url}/files/${hash}`);
      if (here && found) setContent(found);
    };
    if (!skill.broken) read().catch((err: Error) => here && setError(err.message));
    return () => { here = false; };
  }, [url, from]);
  return <div className="inside" role="row"><div role="cell">{error && <p className="err">{error}</p>}{content && <><SkillFiles files={content.files} /><LeftOut of={content.left_out} /></>}<footer>{children}</footer></div></div>;
}

function Row({ name, says, scripts, broken, open, flip, cells, children }: { name: string; says: string; scripts: boolean; broken?: boolean; open: boolean; flip: () => void; cells: ReactNode; children: ReactNode }) {
  return <div className="skill" role="rowgroup"><div className="line" role="row"><span className="name" role="rowheader"><button type="button" aria-expanded={open} onClick={flip}><Icon name="into" size={14} />
    <span><b>{name}</b>{scripts && <em>{T("带脚本", "has scripts")}</em>}{broken && <em className="bad">{T("用不了", "cannot be used")}</em>}<small>{says}</small></span></button></span>{cells}</div>{open && children}</div>;
}

export function SkillsPage({ desk, dialog }: { desk: Desk; /** The system's own folder dialog can be shown. */ dialog: boolean }) {
  const url = `/api/live/projects/${q(desk.projectId)}/skills`;
  const { data, error, read } = useRead<SkillsOverview>(url);
  const { busy, act } = useAct();
  const say = useSay();
  const [open, setOpen] = useState(""), [more, setMore] = useState(false), [adding, setAdding] = useState<Start | null>(null);
  const [change, setChange] = useState<{ skill: AddedSkill; of: SkillChange } | null>(null);
  // A tick shows at once and is sent after those before it: several boxes are often clicked in a row.
  const [meant, setMeant] = useState<Record<string, boolean>>({}), line = useRef(Promise.resolve()), waiting = useRef(0);
  const team = desk.entities.map((e) => `${e.agent_id}${e.name}`).join();
  useEffect(() => { void read(); }, [team]);

  if (!data) return <section className="kept" aria-label={T("技能", "Skills")}>{error && <p className="err">{error}</p>}</section>;
  const { agents, added, found } = data;
  const able = agents.filter((a) => !a.why), one = (s: AddedSkill) => `${url}/${q(s.skill_id)}`;
  const uses = (s: AddedSkill, a: SkillAgent) => meant[`${s.skill_id} ${a.agent_id}`] ?? s.agents.includes(a.agent_id);
  const tick = (agent: SkillAgent, on: boolean, skills: AddedSkill[]) => {
    setMeant((now) => ({ ...now, ...Object.fromEntries(skills.map((s) => [`${s.skill_id} ${agent.agent_id}`, on])) }));
    waiting.current += 1;
    line.current = line.current.then(async () => {
      try { for (const s of skills) await api(`${one(s)}/agents/${q(agent.agent_id)}`, "PUT", { on }); } catch (err) { say((err as Error).message, true); }
      waiting.current -= 1;
      if (!waiting.current) await read();
      if (!waiting.current) setMeant({});
    });
  };
  const remove = (s: AddedSkill) => void act(async () => {
    const back = await api<{ hash: string; agents: string[] }>(one(s), "DELETE");
    await read();
    say(T(`已移除 ${s.name}`, `${s.name} is removed`), () => void act(async () => { await api(url, "POST", { ...back, agents: back.agents.filter((id) => able.some((a) => a.agent_id === id)) }); await read(); say(T("已放回来", "It is back")); }));
  });
  const check = (s: AddedSkill) => void act(async () => {
    const of = await api<SkillChange>(`${one(s)}/check`, "POST");
    if (of.files.length) setChange({ skill: s, of }); else say(T("没有变化，用的就是最新的", "Nothing changed: this is the latest"));
  });
  const flip = (key: string) => setOpen(open === key ? "" : key);
  const addedRow = (s: AddedSkill) => <Row key={s.skill_id} name={s.name} says={s.description} scripts={s.scripts} broken={s.broken} open={open === s.skill_id} flip={() => flip(s.skill_id)}
    cells={agents.map((a) => { const on = uses(s, a), why = whyNot(a);
      return <label key={a.agent_id} className="cell" role="cell" title={why ?? (on ? T(`${a.name} 会用到`, `${a.name} uses it`) : T(`${a.name} 不用`, `${a.name} does not use it`))}><input type="checkbox" checked={on} disabled={why !== null && !on} aria-label={T(`${a.name} 用 ${s.name}`, `${a.name} uses ${s.name}`)} onChange={() => tick(a, !on, [s])} /></label>; })}>
    <Inside url={url} skill={s}><small>{T("来自", "From")} {cameFrom(s.source)}</small><button type="button" className="ghost s" disabled={busy} onClick={() => check(s)}>{T("检查更新", "Check for changes")}</button><button type="button" className="ghost s" disabled={busy} onClick={() => remove(s)}>{T("移除", "Remove")}</button></Inside></Row>;
  const foundRow = (s: FoundSkill) => <Row key={keyOf(s)} name={s.name} says={s.description} scripts={s.scripts} broken={s.broken} open={open === keyOf(s)} flip={() => flip(keyOf(s))}
    cells={agents.map((a) => { const reads = s.agents[a.agent_id], word = fixedWord(s, a);
      return <span key={a.agent_id} className="cell fixed" role="cell" title={word} aria-label={word}>{reads ? <Icon name="check" size={16} /> : reads === false ? "–" : "?"}</span>; })}>
    <Inside url={url} skill={s}><small>{s.kind === "home" ? `~/${s.place}` : s.place}</small>{!s.broken && <button type="button" className="ghost s" title={T("存一份到这个项目，再选给谁用。原来那份谁读得到，还是照旧。", "Keeps a copy for this project, for the agents you choose. Who finds the original does not change.")} onClick={() => setAdding({ kind: s.kind, place: s.place })}>{T("加一份，自己选给谁", "Add a copy and choose who gets it")}</button>}</Inside></Row>;
  const [inCode, onHere] = [found.filter((s) => s.kind === "project"), found.filter((s) => s.kind === "home")];
  const notes = reasons(agents);

  return <section className="kept" aria-label={T("技能", "Skills")}><div className="inner"><header className="lead with"><div><h2>{T("技能", "Skills")}</h2><p>{T("教 Agent 怎么做某一类事。勾上谁，谁就会在用得到的时候自己翻看。", "They teach an agent how to do one kind of work. Whoever is ticked looks into it when it is of use.")}</p></div>
    <Menu align="end" trigger={<button type="button"><Icon name="plus" />{T("添加技能", "Add a skill")}</button>} entries={[
      { id: "folder", label: T("选文件夹", "Choose a folder"), icon: <Icon name="folder" />, onPick: () => setAdding("folder") }, { id: "git", label: T("从 Git 地址", "From a Git address"), icon: <Icon name="branch" />, onPick: () => setAdding("git") }]} /></header>
    {error && <p className="err">{error}</p>}
    {!agents.length && <p className="calm">{T("画布上还没有 Agent。先添加一个，再来分配技能。", "There is no agent on the canvas yet. Add one first.")}</p>}
    <div className="skilltable" role="table" aria-label={T("哪个 Agent 用哪些技能", "Which agent uses which skill")} style={{ "--n": Math.max(agents.length, 1) } as React.CSSProperties}>
      <div className="line heads" role="row"><span className="name" role="columnheader" aria-label={T("技能", "Skill")} />{agents.map((a) => { const has = added.filter((s) => uses(s, a)), all = added.length > 0 && has.length === added.length, why = whyNot(a);
        const word = why ?? (!added.length ? a.name : all ? T(`${a.name} 一个都不用`, `${a.name} uses none of them`) : T(`${a.name} 全都用`, `${a.name} uses all of them`));
        return <Tip key={a.agent_id} text={word}><span className="cell" role="columnheader"><button type="button" className="ghost" aria-label={word} aria-disabled={why !== null || !added.length || undefined} onClick={() => { if (!why && added.length) tick(a, !all, added.filter((s) => uses(s, a) === all)); }}>
          <AgentMark small {...markOf(desk, a.agent_id)} /><span>{a.name}</span></button></span></Tip>; })}</div>
      {inCode.length > 0 && <div className="bunch"><h3>{T("项目自带", "In the project")}<small>{T("在代码仓库里，谁读得到由各家自己决定", "In the repository; each product decides by itself who finds them")}</small></h3>{inCode.map(foundRow)}</div>}
      <div className="bunch"><h3>{T("你添加的", "Added by you")}<small>{T("只交给勾上的 Agent", "Handed only to the agents you tick")}</small></h3>{added.length ? added.map(addedRow) : <p className="calm">{T("还没有。可以选一个文件夹，或者填一个 Git 地址。", "None yet. Choose a folder or enter a Git address.")}</p>}</div>
      {onHere.length > 0 && <div className="bunch"><h3><button type="button" className="ghost" aria-expanded={more} onClick={() => setMore(!more)}><Icon name="into" size={14} />{T("这台电脑上已有的", "Already on this computer")}<small>{T(`${onHere.length} 个，你自己给各家装的`, `${onHere.length}, installed by you for the products`)}</small></button></h3>{more && onHere.map(foundRow)}</div>}
    </div>
    <div className="skillnotes">{notes.map((n) => <p key={n}>{n}</p>)}
      <p>{T("没勾上的 Agent 不会知道有这个技能，也没法按名字打开它。但这不是给文件上锁：如果它的权限能读整台电脑，它还是可能碰到原来的文件。取消勾选以后，它在原来的对话里读过的内容也还在那段对话里。", "An agent that is not ticked is not told of the skill and cannot open it by name. That is no lock on files: one that may read the whole computer could still come across the original. After you take a tick away, what the agent has read stays in the conversation it read it in.")}</p>
      {agents.some((a) => !a.here) && <p>{T("别的电脑上你自己装了哪些技能，这里看不到。", "Skills you installed yourself on other computers are not shown here.")}</p>}</div></div>
    {adding && <Adding start={adding} url={url} able={able} desk={desk} dialog={dialog} taken={added.map((s) => s.name)} onClose={() => setAdding(null)} onAdded={() => void read()} />}
    {change && <Dialog title={T(`${change.skill.name} 改了什么`, `What changed in ${change.skill.name}`)} wide onClose={() => setChange(null)}>
      {change.of.files.map((f) => <Changed key={f.path} {...f} />)}
      <div className="acts end"><button type="button" className="pri" disabled={busy} onClick={() => void act(async () => { await api(`${one(change.skill)}/replace`, "POST", { hash: change.of.hash }); setChange(null); await read(); say(T(`${change.skill.name} 已换成新的`, `${change.skill.name} is up to date`)); })}>{T("换成新的", "Use the new version")}</button>
        <button type="button" className="ghost" onClick={() => setChange(null)}>{T("先不换", "Keep the old one")}</button></div></Dialog>}</section>;
}

function Changed({ path, was, now }: SkillChange["files"][number]) {
  const word = !was ? T("新增", "new") : !now ? T("删掉了", "deleted") : "";
  const readable = (was?.text ?? "") + (now?.text ?? "") !== "" && (!was || was.text !== null) && (!now || now.text !== null);
  return <section className="changedfile"><h3><Icon name={(now ?? was)?.script ? "code" : "file"} size={14} />{path}{(now ?? was)?.script && <em>{T("脚本", "script")}</em>}{word && <small>{word}</small>}</h3>
    {readable ? <Safe patch={now?.text ?? ""}><Suspense fallback={<pre className="rawpatch">{now?.text}</pre>}><TwoFiles path={path} was={was?.text ?? ""} now={now?.text ?? ""} theme={storedTheme()} /></Suspense></Safe> : <p className="h">{T("不是文字，这里看不了", "Not text, so it cannot be shown here")}</p>}
    {(was?.cut || now?.cut) && <p className="h">{T("太长，只比较了开头", "Too long: only the beginning is compared")}</p>}</section>;
}

/** Say where it is, look at what is in it, choose who gets it. */
function Adding({ start, url, able, desk, dialog, taken, onClose, onAdded }: { start: Start; url: string; able: SkillAgent[]; desk: Desk; dialog: boolean; taken: string[]; onClose: () => void; onAdded: () => void }) {
  const { busy, act } = useAct();
  const say = useSay();
  const [place, setPlace] = useState(""), [browsing, setBrowsing] = useState(false), [skills, setSkills] = useState<Looked[] | null>(null);
  const [content, setContent] = useState<SkillContent | null>(null), [to, setTo] = useState<string[]>(able.map((a) => a.agent_id));
  const see = async (s: SkillContent) => setContent(await api<SkillContent>(`${url}/files/${s.hash}`));
  const look = (kind: string, at: string) => void act(async () => {
    const { skills: seen } = await api<{ skills: Looked[] }>(`${url}/look`, "POST", { kind, place: at });
    setSkills(seen);
    const only = seen.length === 1 ? seen[0]! : null;
    if (only && only.error === undefined) await see(only);
  });
  useEffect(() => { if (typeof start === "object") look(start.kind, start.place); }, []);
  const add = (c: SkillContent) => void act(async () => {
    await api(url, "POST", { hash: c.hash, agents: to });
    onAdded();
    say(T(`已添加 ${c.name}`, `${c.name} is added`));
    if (skills!.length > 1) setContent(null); else onClose();
  });
  const scripts = content?.files.filter((f) => f.script).length ?? 0;
  const title = content ? T("看一眼再添加", "Look before you add it") : skills ? T(`里面有 ${skills.length} 个技能`, `${skills.length} skills in it`) : start === "git" ? T("从 Git 地址添加", "Add from a Git address") : T("从文件夹添加", "Add from a folder");
  return <Dialog title={title} onClose={onClose}>
    {content ? <div className="lookat"><h4>{content.name}<small>{content.description}</small></h4>
      {scripts > 0 && <div className="warned"><Icon name="warn" /><div><b>{T(`里面有 ${scripts} 个脚本`, scripts === 1 ? "There is a script in it" : `There are ${scripts} scripts in it`)}</b><small>{T("用到它的 Agent 会在自己的权限里运行脚本。不认识的来源，请先看完再加。", "An agent that uses the skill runs them with its own permissions. Read them first if you do not know who wrote them.")}</small></div></div>}
      <SkillFiles files={content.files} unfold /><LeftOut of={content.left_out} />
      <fieldset><legend>{T("给谁用", "Who gets it")}</legend>{able.map((a) => <label key={a.agent_id} className="o"><input type="checkbox" checked={to.includes(a.agent_id)} onChange={() => setTo((now) => (now.includes(a.agent_id) ? now.filter((id) => id !== a.agent_id) : [...now, a.agent_id]))} /><AgentMark small {...markOf(desk, a.agent_id)} /><span>{a.name}</span></label>)}
        {!able.length && <p className="h">{T("现在没有能勾的 Agent，可以先加进来。", "No agent can be ticked now; you can add it all the same.")}</p>}</fieldset>
      <div className="acts end"><button type="button" className="pri" disabled={busy || taken.includes(content.name)} onClick={() => add(content)}>{T("添加", "Add")}</button><button type="button" className="ghost" onClick={() => (skills && skills.length > 1 ? setContent(null) : onClose())}>{skills && skills.length > 1 ? T("返回", "Back") : T("取消", "Cancel")}</button>
        {taken.includes(content.name) && <p className="h">{T(`这个项目已经有叫 ${content.name} 的技能，先移除那一个`, `This project already has a skill called ${content.name}; remove that one first`)}</p>}</div></div>
      : skills ? <div className="skillpick">{skills.map((s) => (s.error !== undefined ? <div key={s.folder}><b>{s.folder || T("这个文件夹", "This folder")}</b><small className="bad">{s.error}</small></div>
        : <button type="button" key={s.folder} className="row" disabled={busy} onClick={() => void act(() => see(s))}><span><b>{s.name}</b><small>{s.description}</small></span>{taken.includes(s.name) && <em>{T("已有", "added")}</em>}<Icon name="into" size={14} /></button>))}</div>
        : start === "git" ? <form onSubmit={(e) => { e.preventDefault(); if (place.trim()) look("git", place.trim()); }}><input autoFocus value={place} aria-label={T("Git 地址", "Git address")} placeholder="https://github.com/…" onChange={(e) => setPlace(e.target.value)} />
          <p className="h">{T("先读出来给你看，不会马上添加。私有仓库用你在「连接」里登录的账号。", "It is read and shown to you first, not added at once. A private repository uses the account you signed in with under “Connections”.")}</p>
          <div className="acts"><button className="pri" disabled={busy || !place.trim()}>{busy ? T("正在读…", "Reading…") : T("读取", "Read it")}</button><button type="button" className="ghost" onClick={onClose}>{T("取消", "Cancel")}</button></div></form>
          : start === "folder" ? <>{browsing ? <Folders start={place} label={T("读这个文件夹", "Read this folder")} onClose={() => setBrowsing(false)} onPick={(path) => { setPlace(path); setBrowsing(false); look("folder", path); }} />
            : <><p className="h">{T("选放着 SKILL.md 的文件夹；里面有好几个技能也可以。", "Choose the folder that holds SKILL.md, or one that holds several skills.")}</p><ChooseFolder dialog={dialog} start={place} main={!busy} onBrowse={() => setBrowsing(true)} onPick={(path) => { setPlace(path); look("folder", path); }} />{busy && <p className="h">{T("正在读…", "Reading…")}</p>}</>}</>
            : <p className="h">{T("正在读…", "Reading…")}</p>}
  </Dialog>;
}
