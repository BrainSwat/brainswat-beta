// One project, one window: which project this window shows, which ones are open in others, and the way to them.
import { useCallback, useEffect, useRef, useState } from "react";

const LOCK = "bswat-project:", LAST = "bswat-project";

/** The project of a window stands in its address: a reload finds it again, and the window program (`desktop/`) tells its
    windows apart by it. */
export const asked = (): string | null => new URLSearchParams(location.search).get("project");
/** The project a new window will probably show, as far as that can be said before anything was read. */
export const likely = (): string | null => asked() ?? localStorage.getItem(LAST);
export const address = (id: string): string => `/app/?project=${encodeURIComponent(id)}`;

/** The projects that are open in any window, this one included. A window holds a lock for as long as it shows a project,
    and the browser takes it back when the window is gone, also after a crash. Over plain http from another computer a
    browser has no locks: then nothing is known, and a project is only kept to one window by the window's name. */
export async function openProjects(): Promise<Set<string>> {
  const held = (await navigator.locks?.query())?.held ?? [];
  return new Set(held.flatMap((lock) => (lock.name?.startsWith(LOCK) ? [lock.name.slice(LOCK.length)] : [])));
}

/** Which project a new window shows: the one it was opened for; else the last one used, unless another window has it. */
export function firstProject(ids: string[], wanted: string | null, open: Set<string>, last = localStorage.getItem(LAST)): string | undefined {
  if (wanted !== null && ids.includes(wanted)) return wanted;
  const free = ids.filter((id) => !open.has(id));
  return free.find((id) => id === last) ?? free[0] ?? ids.find((id) => id === last) ?? ids[0];
}

/** To the window of this project, which is opened when it has none. One that is alive gets nothing but a new end of its
    address, so its page is not loaded again; one that shows the project but does not hold it any more has crashed, and is.
    The window program answers with nothing at all: `blocked` is called when the project is still not open some seconds later. */
export async function toWindow(id: string, blocked: () => void): Promise<void> {
  const alive = !navigator.locks || (await openProjects()).has(id);
  const there = window.open(`${address(id)}${alive ? "#here" : ""}`, `bswat-${id}`, `popup,width=1240,height=800,left=${window.screenX + 60},top=${window.screenY + 60}`);
  if (there) there.focus();
  else if (navigator.locks) setTimeout(() => void openProjects().then((open) => { if (!open.has(id)) blocked(); }), 5000);
}

/** The projects open in other windows, and the function that looks again. Null until it is known. */
export function useOpenProjects(): [Set<string> | null, () => void] {
  const [open, setOpen] = useState<Set<string> | null>(null);
  const look = useCallback(() => void openProjects().then((now) => setOpen((old) => (old && [...old].sort().join("\n") === [...now].sort().join("\n") ? old : now))), []);
  useEffect(() => { look(); window.addEventListener("focus", look); return () => window.removeEventListener("focus", look); }, [look]);
  return [open, look];
}

/** This window shows this project. `taken`: another window does already; `take` has it here instead, and the other says so. */
export function useWindow(projectId: string | null, name: string | undefined): { taken: boolean; take: () => void } {
  const [taken, setTaken] = useState(false);
  const [turn, setTurn] = useState(0);
  const stealing = useRef(false);
  useEffect(() => { document.title = name ? `${name} · BrainSwat` : "BrainSwat"; }, [name]);
  useEffect(() => {
    if (!projectId) return;
    const here = () => history.replaceState(null, "", address(projectId));
    here();
    window.name = `bswat-${projectId}`;
    localStorage.setItem(LAST, projectId);
    window.addEventListener("hashchange", here); // somebody came here from another window
    return () => window.removeEventListener("hashchange", here);
  }, [projectId]);
  useEffect(() => {
    setTaken(false);
    if (!projectId || !navigator.locks) return;
    let left = false, letGo = () => {};
    const off = new AbortController();
    const hold = () => { clearTimeout(slow); setTaken(false); return new Promise<void>((done) => { letGo = done; if (left) done(); }); };
    // After a reload the page before may still hold it for a moment. Whoever waits gets it when the other window goes.
    const slow = setTimeout(() => setTaken(true), 1000);
    const wait = () => { if (!left) void navigator.locks.request(LOCK + projectId, { signal: off.signal }, hold).catch(lost); };
    const lost = () => { if (!left) { clearTimeout(slow); setTaken(true); wait(); } };
    if (stealing.current) void navigator.locks.request(LOCK + projectId, { steal: true }, hold).catch(lost); else wait();
    stealing.current = false;
    return () => { left = true; clearTimeout(slow); off.abort(); letGo(); };
  }, [projectId, turn]);
  return { taken, take: () => { stealing.current = true; setTurn((n) => n + 1); } };
}
