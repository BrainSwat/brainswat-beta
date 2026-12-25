// How wide the sidebar and the conversation are. No React here except the hook that keeps a width.
import { useState } from "react";

export interface Limits { min: number; max: number; /** What is left of it when it is folded. */ rail: number }
export const SIDE: Limits = { min: 180, max: 360, rail: 52 };
export const TALK: Limits = { min: 320, max: 640, rail: 0 };
/** What the middle keeps, whatever is pulled over it. */
export const MIDDLE = 360;

/** Pulled past this, a column that is at its widest (`most`) covers all there is; back at `most` it stands beside the rest again. */
export const coverAt = (most: number, all: number): number => (most + all) / 2;

/** The width in the store, brought within the limits; null when there is none. */
export function within(stored: string | null, { min, max }: Limits): number | null {
  const px = Number(stored);
  return stored && Number.isFinite(px) ? Math.min(max, Math.max(min, Math.round(px))) : null;
}

/** Whether the middle, between the sidebar and the right column, can hold two tabs beside each other. Worked out from the
    widths that were chosen, never measured: what is measured changes with the answer. */
/** The classes of the whole page. A phone has no sidebar to fold: folded, its header would lose the project's name. */
export const pageClass = (folded: boolean, phone: boolean, project: boolean): string => [folded && !phone && "shut", !project && "bareapp"].filter(Boolean).join(" ");
export const roomForTwo = (width: number, side: number, column: number): boolean => width - side - 10 - column >= 600;

/** The width the operator gave it, else `start`. Each window keeps its own; a new one starts from the last one given anywhere. */
export function useWidth(name: string, limits: Limits, start: number): [number, (px: number | null) => void] {
  const key = `bswat-width-${name}`;
  const [px, setPx] = useState(() => within(sessionStorage.getItem(key) ?? localStorage.getItem(key), limits));
  return [px ?? start, (next) => {
    for (const store of [sessionStorage, localStorage]) if (next === null) store.removeItem(key); else store.setItem(key, String(next));
    setPx(next);
  }];
}
