import { useSyncExternalStore } from "react";
import { T } from "./i18n";

export type Theme = "system" | "light" | "dark";
const KEY = "bswat-theme"; // the classic view reads it too; without it both follow the system
const NAMES: [Theme, string, string][] = [["system", "跟随系统", "Follow system"], ["light", "浅色", "Light"], ["dark", "深色", "Dark"]];

export const storedTheme = (): Theme => { const saved = localStorage.getItem(KEY); return saved === "light" || saved === "dark" ? saved : "system"; };
const watching = new Set<() => void>();
export const watchTheme = (draw: () => void): (() => void) => { watching.add(draw); return () => void watching.delete(draw); };
/** The page takes on what is stored: here or in another window. */
function wear(): void {
  const now = storedTheme();
  if (now === "system") delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = now;
  watching.forEach((draw) => draw());
}
export function setTheme(next: Theme): void {
  if (next === "system") localStorage.removeItem(KEY); else localStorage.setItem(KEY, next);
  wear();
}
/** A window hears of what the other windows store, never of its own. */
export const followTheme = (): void => window.addEventListener("storage", (e) => { if (e.key === KEY || e.key === null) wear(); });

export function ThemeChoice({ onDone }: { onDone?: () => void }) {
  const now = useSyncExternalStore(watchTheme, storedTheme);
  return <div className="seg" role="group" aria-label={T("外观", "Appearance")}>{NAMES.map(([v, zh, en]) =>
    <button type="button" key={v} aria-pressed={v === now} onClick={() => { setTheme(v); onDone?.(); }}>{T(zh, en)}</button>)}</div>;
}
