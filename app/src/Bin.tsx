// The bin on the canvas: a card that is dragged for a while can be let go over it, which takes it off as the Delete key does.
import { useRef } from "react";
import { T } from "./i18n";
import type { Box } from "./sequence";
import { Icon } from "./ui";

/** How long a drag goes on before the bin comes: a card that is only pushed into place never brings it up. */
export const BIN_AFTER = 350;
/** How long a card takes into it, as `--open` in tokens.css. */
export const BIN_TAKES = 200;
const SIZE = 72, EDGE = 12; // as #bin in canvas.css
const REACH = 32;
const ZOOM_ROW = 44; // the row at the foot of the canvas that #zoom has; it steps aside for the bin

/** Why a card always stays; `takeOff` refuses the same ones and says it at length. */
export type Stays = "plans" | "project" | null;
/** `near`: there to be used, `over`: letting go would use it, `in`: the card is in it, `gone`: off the canvas, though the page may not have read it yet. */
export interface Held { id: string; stage: "near" | "over" | "in" | "gone"; stays: Stays; grab: { x: number; y: number } }
type Spot = { x: number; y: number };

/** How far above the canvas's lower edge it stands: clear of what lies over the canvas there. */
export const binFoot = (covered: number): number => EDGE + Math.max(0, covered - ZOOM_ROW);
/** Where it is on the canvas, in pixels of the screen, whatever the zoom. */
export const binBox = (height: number, covered: number): Box => ({ x: EDGE, y: height - binFoot(covered) - SIZE, w: SIZE, h: SIZE });
export const middleOf = (box: Box): Spot => ({ x: box.x + box.w / 2, y: box.y + box.h / 2 });
const within = (box: Box, at: Spot, by = 0) => at.x >= box.x - by && at.x <= box.x + box.w + by && at.y >= box.y - by && at.y <= box.y + box.h + by;

/** Whether a card is over the bin: the pointer is on it or close by, or the card lies on its middle. */
export const overBin = (bin: Box, pointer: Spot, card: Box): boolean => within(bin, pointer, REACH) || within(card, middleOf(bin));

/** The same all through one drag. A card picked up where the bin comes up has to leave that place first: moving it a little there is no wish to lose it. */
export function binWatch(bin: Box, pointer: Spot, card: Box): (pointer: Spot, card: Box) => boolean {
  let left = !overBin(bin, pointer, card);
  return (at, box) => {
    const over = overBin(bin, at, box);
    left ||= !over;
    return left && over;
  };
}

/** Not for a screen reader: the Delete key and the button in the card's settings do the same. */
export function Bin({ held, covered }: { held: Held | null; covered: number }) {
  const last = useRef(held); // it leaves looking as it was
  if (held && held.stage !== "gone") last.current = held;
  const on = held !== null && held.stage !== "gone";
  const look = last.current, over = look !== null && look.stage !== "near";
  const word = over && look.stays === "plans" ? T("正在规划", "It plans") : over && look.stays ? T("项目留着", "It stays") : T("拿掉", "Take off");
  return <div id="bin" aria-hidden="true" className={`${on ? "on" : ""} ${over ? (look.stays ? "no" : "over") : ""}`} style={{ bottom: binFoot(covered) }}><Icon name="trash" size={24} /><span>{word}</span></div>;
}
