// What the planner remembers, a page of its own: the notes of this project beside those that hold in every project.
import { DndContext, DragOverlay, PointerSensor, pointerWithin, useDraggable, useDroppable, useSensor, useSensors } from "@dnd-kit/core";
import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { markOf, type Desk } from "./Actions";
import { AgentMark } from "./Agent";
import { api, q, useRead } from "./api";
import { Menu } from "./controls";
import { T, clock, shortClock } from "./i18n";
import { Icon } from "./icons";
import { whileSeen } from "./sight";
import { State } from "./State";
import type { Memory, Note } from "./types";
import { useAct, useSay } from "./ui";

type Layer = "project" | "service";
type What = "edit" | "move" | "keep" | "drop";
const other = (layer: Layer): Layer => (layer === "project" ? "service" : "project");
const urlOf = (note: Note) => `/api/live/memory/${q(note.note_id)}`;

/** Its text is kept until it is saved or left on purpose: Enter saves, Escape leaves. */
function Write({ start = "", most, busy, save, leave }: { start?: string; most: number; busy: boolean; save: (text: string) => void; leave: () => void }) {
  const [text, setText] = useState(start);
  const said = text.split(/\s+/).filter(Boolean).join(" "), size = [...said].length; // as the server keeps and counts it
  const send = () => { if (said && size <= most && !busy) save(said); };
  return <form className="writenote" onSubmit={(e) => { e.preventDefault(); send(); }}>
    <textarea autoFocus rows={3} value={text} aria-label={T("要记住的事", "What to remember")} placeholder={T("例如：改数据库结构之前先问我", "For example: ask me before changing the database")} onChange={(e) => setText(e.target.value)} onFocus={(e) => e.target.setSelectionRange(start.length, start.length)}
      onKeyDown={(e) => { if (e.key === "Escape") { e.stopPropagation(); leave(); } if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send(); } }} />
    <div><small className={size > most ? "over" : ""}>{size} / {most}</small><span className="grow" /><button type="button" className="ghost s" onClick={leave}>{T("取消", "Cancel")}</button><button className="pri s" disabled={busy || !said || size > most}>{T("记住", "Remember")}</button></div></form>;
}

function By({ note, desk, openTalk }: { note: Note; desk: Desk; openTalk?: (source: NonNullable<Note["source"]>) => void }) {
  const mine = note.author === "operator", from = note.source;
  const title = from && (from.title || T("没有标题", "Untitled"));
  const said = mine ? from ? T("你改过，来自", "Changed by you, from ") : T("你写的", "Written by you") : from ? T("规划者记的，来自", "Noted in ") : T("规划者记的", "Noted by the orchestrator");
  return <small className="by">{!mine && <AgentMark small {...markOf(desk, note.author)} />}<span title={mine ? undefined : note.author_name}>{said}</span>
    {from && <button type="button" className="link" disabled={!openTalk} title={T("打开这次对话", "Open this conversation")} onClick={() => openTalk?.(from)}>{T(`「${title}」`, `“${title}”`)}</button>}<time title={clock(note.updated_at)}>{shortClock(note.updated_at)}</time></small>;
}

function Card({ note, layer, here, full, lead, busy, desk, act, openTalk }: {
  note: Note; layer: Layer; here: string; /** The other layer has no room. */ full: boolean; lead: boolean; busy: boolean; desk: Desk; act: (what: What) => void; openTalk: (source: NonNullable<Note["source"]>) => void;
}) {
  const { setNodeRef, listeners, isDragging } = useDraggable({ id: note.note_id, data: { note, layer } });
  const asks = note.suggestion === "pending";
  return <article ref={setNodeRef} className={`note1 ${isDragging ? "away" : ""}`} {...listeners}>
    <button type="button" className="words" onClick={() => act("edit")} title={T("点一下就能改", "Click to change it")}>{note.text}</button>
    <Menu align="end" trigger={<button type="button" className="ghost only more" aria-label={T("这一条", "This note")}><Icon name="more" /></button>} entries={[
      { id: "edit", label: T("改", "Edit"), icon: <Icon name="ask" />, onPick: () => act("edit") },
      { id: "move", label: layer === "project" ? T("用到所有项目", "Use in every project") : T(`只用在 ${here}`, `Only in ${here}`), hint: full && T("那边满了，先删一条", "No room there: delete one first"), off: full, icon: <Icon name="swap" />, onPick: () => act("move") }, "-",
      { id: "drop", label: T("删除", "Delete"), icon: <Icon name="trash" />, danger: true, onPick: () => act("drop") }]} />
    <By note={note} desk={desk} openTalk={openTalk} />
    {asks && <div className="suggests"><State is="you" size={14} /><span>{full ? T("建议用到所有项目，但那边满了", "Suggested for every project, but there is no room") : T("建议用到所有项目", "Suggested for every project")}</span>
      <button type="button" className={`s ${lead ? "you" : ""}`} disabled={busy || full} onClick={() => act("move")}>{T("同意", "Agree")}</button><button type="button" className="s" disabled={busy} onClick={() => act("keep")}>{T("不用", "No")}</button></div>}
  </article>;
}

/** `lead`: the orange button of the window is here. */
export function MemoryPage({ here, desk, lead, openTalk }: { here: string; desk: Desk; lead: boolean; openTalk: (source: NonNullable<Note["source"]>) => void }) {
  const url = `/api/live/projects/${q(desk.projectId)}/memory`;
  const { data, error, read } = useRead<Memory>(url);
  const { busy, act } = useAct();
  const say = useSay();
  const [writing, setWriting] = useState<string | null>(null); // the id of a note, or the layer that gets a new one
  const [held, setHeld] = useState<{ note: Note; layer: Layer } | null>(null);
  const sensors = useSensors(useSensor(PointerSensor, { activationConstraint: { distance: 6 } }));
  const asked = desk.ws.inbox.filter((i) => i.kind === "memory_suggestion").map((i) => i.note_id).join();
  // The planner writes here too. What is being written stays on screen meanwhile.
  const quiet = writing !== null || held !== null;
  useEffect(() => { if (!quiet) return whileSeen(() => void read(), 10_000); }, [quiet, read]);
  useEffect(() => { if (!quiet) void read(); }, [asked]);
  const send = (path: string, method: string, body?: unknown, done?: () => void) => void act(async () => { await api(path, method, body); await Promise.all([read(), desk.refresh()]); done?.(); });

  if (!data) return <section className="kept" aria-label={T("记忆", "Memory")}>{error && <p className="err">{error}</p>}</section>;
  const isFull = (layer: Layer) => data[layer].length >= data.limits[layer];
  const change = (note: Note, layer: Layer, what: What) => {
    const undo = () => send(`${urlOf(note)}/restore`, "POST", undefined, () => say(T("已放回来", "It is back")));
    if (what === "edit") setWriting(note.note_id);
    else if (what === "keep") send(`${urlOf(note)}/keep`, "POST");
    else if (what === "drop") send(urlOf(note), "DELETE", undefined, () => say(T("已删除", "Deleted"), undo));
    else send(`${urlOf(note)}/${layer === "project" ? "promote" : "demote"}`, "POST", layer === "project" ? undefined : { project_id: desk.projectId },
      () => say(layer === "project" ? T("以后每个项目都会照做", "From now on it holds in every project") : T(`以后只在 ${here} 里照做`, `From now on it holds only in ${here}`), undo));
  };
  const first = data.project.find((n) => n.suggestion === "pending")?.note_id;
  const column = (layer: Layer) => <Column key={layer} layer={layer} over={held !== null && held.layer !== layer}>
    <header><h3>{layer === "project" ? here : T("所有项目", "Every project")}</h3><span className={`room ${isFull(layer) ? "full" : ""}`} title={T(`最多 ${data.limits[layer]} 条，因为规划者每次都要全部读一遍`, `At most ${data.limits[layer]}: the orchestrator reads all of them every time`)}>{data[layer].length} / {data.limits[layer]}</span>
      <p>{layer === "project" ? T("只在这个项目里用", "Only for this project") : T("每个项目都用，冲突时听项目的", "For every project; where they disagree, the project's own notes win")}</p></header>
    {data[layer].map((note) => writing === note.note_id
      ? <Write key={note.note_id} start={note.text} most={data.max_chars} busy={busy} leave={() => setWriting(null)} save={(text) => (text === note.text ? setWriting(null) : send(urlOf(note), "PATCH", { text }, () => setWriting(null)))} />
      : <Card key={note.note_id} note={note} layer={layer} here={here} full={isFull(other(layer))} lead={lead && note.note_id === first} busy={busy} desk={desk} act={(what) => change(note, layer, what)} openTalk={openTalk} />)}
    {writing === layer ? <Write most={data.max_chars} busy={busy} leave={() => setWriting(null)} save={(text) => send(url, "POST", { scope: layer, text }, () => setWriting(null))} />
      : isFull(layer) ? <p className="calm">{T("满了。先删一条，或者把两条合成一条。", "Full. Delete one first, or put two into one.")}</p>
        : <button type="button" className="addnote" onClick={() => setWriting(layer)}><Icon name="plus" />{T("添加", "Add")}</button>}
  </Column>;
  return <section className="kept" aria-label={T("记忆", "Memory")}><div className="inner"><header className="lead"><h2>{T("记忆", "Memory")}</h2><p>{T("规划者每次开工前都会读一遍。", "The orchestrator reads all of it before it starts on anything.")}</p></header>
    {error && <p className="err">{error}</p>}
    <DndContext sensors={sensors} collisionDetection={pointerWithin} onDragStart={({ active }) => setHeld(active.data.current as typeof held)} onDragCancel={() => setHeld(null)}
      onDragEnd={({ over }) => { setHeld(null); if (!held || busy || !over || over.id === held.layer) return; if (isFull(other(held.layer))) say(T("那边满了，先删一条", "No room there: delete one first")); else change(held.note, held.layer, "move"); }}>
      <div className="layers">{column("project")}{column("service")}</div>
      {createPortal(<div className="kept over"><DragOverlay dropAnimation={null}>{held && <article className="note1 lifted"><span className="words">{held.note.text}</span><By note={held.note} desk={desk} /></article>}</DragOverlay></div>, document.body)}
    </DndContext></div></section>;
}

function Column({ layer, over, children }: { layer: Layer; /** A note of the other one is held. */ over: boolean; children: React.ReactNode }) {
  const { setNodeRef, isOver } = useDroppable({ id: layer });
  return <section ref={setNodeRef} className={`layer ${over && isOver ? "over" : ""}`} aria-label={layer === "project" ? T("这个项目", "This project") : T("所有项目", "Every project")}>{children}</section>;
}
