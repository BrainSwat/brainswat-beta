// The program whose window this page is in; nothing in a browser. It says so before the page begins to load
// (desktop/src/buttons.rs), and there is no title bar then: window.css lays the page out for it.
import { useSyncExternalStore } from "react";

declare global { var bswatWindow: string | undefined }
export type Shell = "windows" | "macos";
export const shellOf = (said: unknown): Shell | null => (said === "windows" || said === "macos" ? said : null);
export const SHELL = shellOf(globalThis.bswatWindow);

/** This page runs on a phone that was added over Tailscale: its gate says so in the page and refuses what is left out here. */
export const PHONE = globalThis.document?.documentElement?.dataset?.phone !== undefined;

/** Tells the style sheet, and the program that this page draws what a title bar would have. */
export function followShell() { if (SHELL) document.documentElement.dataset.shell = SHELL; }

/** The program writes how the window is now into `data-window`; only macOS changes the layout with it. */
const watch = (tell: () => void) => { const seer = new MutationObserver(tell); seer.observe(document.documentElement, { attributeFilter: ["data-window"] }); return () => seer.disconnect(); };
const full = () => (document.documentElement.dataset.window ?? "").split(" ").includes("fullscreen");
/** The three dots of macOS stand at the top of the sidebar. */
export const useDots = (): boolean => !useSyncExternalStore(watch, full) && SHELL === "macos";
