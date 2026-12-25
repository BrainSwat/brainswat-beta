// The controls, one of each: Base UI gives them their behaviour (keyboard, focus, place on the screen), controls.css their look.
import { AlertDialog } from "@base-ui/react/alert-dialog";
import { Dialog as D } from "@base-ui/react/dialog";
import { Menu as M } from "@base-ui/react/menu";
import { Popover } from "@base-ui/react/popover";
import { Select as S } from "@base-ui/react/select";
import { Switch as W } from "@base-ui/react/switch";
import { Tooltip } from "@base-ui/react/tooltip";
import { Check, ChevronDown, ChevronsUpDown, X } from "lucide-react";
import { Children, isValidElement, useEffect, useState, type ReactElement, type ReactNode, type SyntheticEvent } from "react";
import { T } from "./i18n";

/** Whether something lies above the page, or a card or a line is in the hand on the canvas: Escape and the canvas's keys then belong to it. */
export const isCovered = (): boolean => document.querySelector(".dialog,.pop,.float,#world.held,#pull") !== null;
/** The dialog on top, for what has to stay reachable while nothing outside of it is. */
export const topDialog = (): Element | null => [...document.querySelectorAll(".dialog")].at(-1) ?? null;
const stop = (e: SyntheticEvent) => e.stopPropagation(); // what is opened from a card lies in its React tree: a click in it is none on the card

export function Tip({ text, side = "bottom", children }: { text: ReactNode; side?: "top" | "bottom" | "right"; children: ReactElement }) {
  return <Tooltip.Root><Tooltip.Trigger delay={350} render={children} /><Tooltip.Portal><Tooltip.Positioner className="pos" sideOffset={6} side={side} collisionPadding={8}><Tooltip.Popup className="tip">{text}</Tooltip.Popup></Tooltip.Positioner></Tooltip.Portal></Tooltip.Root>;
}

interface Row { value: string; label: string; hint?: string; off?: boolean; icon?: ReactNode }
interface Group { group: string; off?: boolean; rows: Row[] }
const words = (node: ReactNode): string => Children.toArray(node).map((n) => (typeof n === "string" || typeof n === "number" ? String(n) : "")).join("");
/** `<option>` and `<optgroup>` elements as rows; an option may carry a `data-hint` and, as `data-icon`, a picture. */
export function rowsOf(children: ReactNode): (Row | Group)[] {
  return Children.toArray(children).flatMap((child): (Row | Group)[] => {
    if (!isValidElement<Record<string, unknown>>(child)) return [];
    const p = child.props;
    if (child.type === "optgroup") return [{ group: String(p.label ?? ""), off: Boolean(p.disabled), rows: rowsOf(p.children as ReactNode) as Row[] }];
    const label = words(p.children as ReactNode);
    return [{ value: String(p.value ?? label), label, hint: p["data-hint"] as string | undefined, off: Boolean(p.disabled), icon: p["data-icon"] as ReactNode }];
  });
}

/** Written like a native select, with `<option>`s in it. */
export function Select({ value, onChange, children, ghost, icon, className = "", disabled, id, "aria-label": label }: {
  value: string | number; onChange: (e: { target: { value: string } }) => void; children: ReactNode; ghost?: boolean; icon?: ReactNode; className?: string; disabled?: boolean; id?: string; "aria-label"?: string;
}) {
  const list = rowsOf(children), flat = list.flatMap((r) => ("rows" in r ? r.rows : [r])), now = String(value);
  const row = (r: Row, off?: boolean) => <S.Item key={r.value} value={r.value} disabled={r.off || off} className="item">{r.icon}<span className="grow"><S.ItemText>{r.label}</S.ItemText>{r.hint && <small>{r.hint}</small>}</span>
    <S.ItemIndicator className="tickmark"><Check size={14} /></S.ItemIndicator></S.Item>;
  return <S.Root value={now} disabled={disabled} onValueChange={(v) => { if (v !== null && v !== now) onChange({ target: { value: v } }); }}>
    <S.Trigger id={id} aria-label={label} className={`select ${ghost ? "ghost" : ""} ${className}`} onPointerDown={stop} onClick={stop}>{icon}<span className="now">{flat.find((r) => r.value === now)?.label ?? now}</span>
      {ghost ? <ChevronDown className="chev" size={14} /> : <ChevronsUpDown className="chev" size={14} />}</S.Trigger>
    <S.Portal><S.Positioner sideOffset={6} alignItemWithTrigger={false} align="start" collisionPadding={8} className="pos"><S.Popup className="pop" onPointerDown={stop} onClick={stop}>
      {list.map((r) => ("rows" in r ? <S.Group key={r.group}><S.GroupLabel className="grouplabel">{r.group}</S.GroupLabel>{r.rows.map((x) => row(x, r.off))}</S.Group> : row(r)))}
    </S.Popup></S.Positioner></S.Portal></S.Root>;
}

/** `end`: a mark at the end of the row; `more`: a second thing to do with it, as an icon beside the row. */
export interface Entry { id: string; label: ReactNode; hint?: ReactNode; icon?: ReactNode; end?: ReactNode; danger?: boolean; on?: boolean; off?: boolean; onPick: () => void; more?: { label: string; icon: ReactNode; onPick: () => void } }
/** `"-"` draws a line between entries. */
export function Menu({ trigger, entries, align = "start", below, onOpen }: { trigger: ReactElement; entries: (Entry | "-" | false | null)[]; align?: "start" | "end"; below?: ReactNode; onOpen?: () => void }) {
  const row = (e: Entry) => <M.Item key={e.id} disabled={e.off} className={`item ${e.danger ? "bad" : ""}`} aria-current={e.on || undefined} onClick={e.onPick}>{e.icon}<span className="grow">{e.label}{e.hint && <small>{e.hint}</small>}</span>{e.end}{e.on && <Check className="tickmark" size={14} />}</M.Item>;
  return <M.Root onOpenChange={(open) => { if (open) onOpen?.(); }}><M.Trigger render={trigger} /><M.Portal><M.Positioner sideOffset={6} align={align} collisionPadding={8} className="pos"><M.Popup className="pop" onPointerDown={stop} onClick={stop}>
    {entries.map((e, i) => (!e ? null : e === "-" ? <M.Separator key={i} className="sep" /> : !e.more ? row(e) : <div key={e.id} className="withmore">{row(e)}<M.Item className="item only" aria-label={e.more.label} title={e.more.label} onClick={e.more.onPick}>{e.more.icon}</M.Item></div>))}
    {below}
  </M.Popup></M.Positioner></M.Portal></M.Root>;
}

/** For what takes effect at once; `hint` stands below the name. */
export function Switch({ label, hint, on, busy, disabled, onPick }: { label: string; hint?: ReactNode; on: boolean; busy?: boolean; disabled?: boolean; onPick: (on: boolean) => void }) {
  return <label className="setrow"><span>{label}{hint && <small>{hint}</small>}</span><W.Root className="switch" checked={on} disabled={disabled || busy} aria-busy={busy || undefined} onCheckedChange={onPick}><W.Thumb className="thumb" /></W.Root></label>;
}

/** Two to four choices without an order, all of them in sight. */
/** `onPoint`: told which one is pointed at, by whoever says what it means in a place of its own; else the browser shows the hint. */
export function Segments<V extends string>({ label, options, value, onPick, onPoint }: { label: string; options: { value: V; name: string; hint?: ReactNode; warn?: boolean }[]; value: V; onPick: (value: V) => unknown; onPoint?: (value: V | null) => void }) {
  return <div className="seg" role="group" aria-label={label} onPointerLeave={() => onPoint?.(null)}>{options.map((o) => <button key={o.value} type="button" className={o.warn ? "warn" : ""} aria-pressed={o.value === value} title={!onPoint && typeof o.hint === "string" ? o.hint : undefined}
    onPointerEnter={(e) => { if (e.pointerType === "mouse") onPoint?.(o.value); }} onFocus={(e) => { if (e.currentTarget.matches(":focus-visible")) onPoint?.(o.value); }} onBlur={() => onPoint?.(null)} onClick={() => { if (o.value !== value) void onPick(o.value); }}>{o.name}</button>)}</div>;
}

/** A button that opens a small box beside it; `children` gets a function that closes it. */
/** `side`: where it opens; `plain`: the button has a look of its own. */
export function Opens({ className = "", label, title, face, disabled, side = "bottom", plain, children }: {
  className?: string; side?: "bottom" | "right"; plain?: boolean; label: string; title?: string; face: ReactNode; disabled?: boolean; children: (close: () => void) => ReactNode;
}) {
  const [open, setOpen] = useState(false);
  return <Popover.Root open={open} onOpenChange={setOpen}>
    <Popover.Trigger type="button" className={plain ? className : `opens ${className}`} aria-label={title ? `${label}：${title}` : label} title={open ? undefined : title ?? label} disabled={disabled} onPointerDown={stop} onClick={stop}>{face}</Popover.Trigger>
    <Popover.Portal><Popover.Positioner className="pos" sideOffset={6} side={side} align={side === "right" ? "end" : "start"} collisionPadding={8}><Popover.Popup className="float" aria-label={label} onPointerDown={stop} onClick={stop} onKeyDown={stop}>{children(() => setOpen(false))}</Popover.Popup></Popover.Positioner></Popover.Portal>
  </Popover.Root>;
}

export function Dialog({ title, onClose, children, wide }: { title: string; onClose: () => void; children: ReactNode; wide?: boolean }) {
  return <D.Root open onOpenChange={(open) => { if (!open) onClose(); }}><D.Portal><D.Backdrop className="shade" />
    <D.Popup className={`dialog ${wide ? "wide" : ""}`} onPointerDown={stop} onClick={stop}>
      <header><D.Title>{title}</D.Title><D.Close className="ghost only" aria-label={T("关闭", "Close")}><X size={16} /></D.Close></header>
      <div className="dlgbody">{children}</div></D.Popup></D.Portal></D.Root>;
}

/** `act` is what the button does, in words ("Stop"), never "OK". */
export interface Question { title: string; text?: ReactNode; act: string; danger?: boolean }
/** Before a task is given up. */
export const DROP = (): Question => ({ title: T("放弃这个任务？", "Drop this task?"), text: T("依赖它的任务也做不了。", "Tasks that depend on it cannot run either."), act: T("放弃", "Drop it"), danger: true });
let put: ((asked: { question: Question; answer: (yes: boolean) => void }) => void) | null = null;
/** Asks before something is done. `<Sure />` stands once in the page and shows the question. */
export const sure = (question: Question): Promise<boolean> => new Promise((answer) => (put ? put({ question, answer }) : answer(false)));
export function Sure() {
  const [asked, setAsked] = useState<{ question: Question; answer: (yes: boolean) => void } | null>(null);
  const [open, setOpen] = useState(false); // the words stay while the box fades out
  useEffect(() => { put = (next) => { setAsked(next); setOpen(true); }; return () => { put = null; }; }, []);
  const end = (yes: boolean) => { asked?.answer(yes); setOpen(false); };
  const q = asked?.question;
  return <AlertDialog.Root open={open} onOpenChange={(next) => { if (!next) end(false); }}><AlertDialog.Portal><AlertDialog.Backdrop className="shade" forceRender /><AlertDialog.Popup className="dialog ask-first" onPointerDown={stop} onClick={stop}>
    <AlertDialog.Title>{q?.title}</AlertDialog.Title>{q?.text && <AlertDialog.Description render={<div />}>{q.text}</AlertDialog.Description>}
    <footer><AlertDialog.Close>{T("先不", "Not now")}</AlertDialog.Close><button type="button" className={q?.danger ? "danger" : "pri"} onClick={() => end(true)}>{q?.act}</button></footer>
  </AlertDialog.Popup></AlertDialog.Portal></AlertDialog.Root>;
}
