import { useSyncExternalStore } from "react";
import { MOST_FILES, at, nameOf, tooLarge, type Added } from "./attach";
import { api, q } from "./api";
import type { MessageFile } from "./types";

// Those that have arrived are kept per window like the text beside them (`useDraft.ts`); the server drops them after a day.
const KEY = "bswat-files";
let all: readonly Added[] = (() => { try { return JSON.parse(sessionStorage.getItem(KEY) ?? "[]") as Added[]; } catch { return []; } })();
const watchers = new Set<() => void>();
const onTheWay = new Map<string, AbortController>();
function set(next: readonly Added[]): void {
  all = next;
  try { sessionStorage.setItem(KEY, JSON.stringify(all.filter((one) => one.file))); } catch { /* not kept over a reload */ }
  watchers.forEach((tell) => tell());
}
const watch = (tell: () => void) => { watchers.add(tell); return () => void watchers.delete(tell); };
const change = (key: string, what: Partial<Added>) => set(all.map((one) => (one.key === key ? { ...one, ...what } : one)));

/** What was added in the box of this place. The list is the same object until something in the window's files changes. */
export function useFiles(place: string): Added[] {
  const now = useSyncExternalStore(watch, () => all);
  return at(now, place);
}
export const hasFiles = (place: string): boolean => at(all, place).length > 0;
export const moveFiles = (from: string, to: string): void => { if (from !== to && hasFiles(from)) set(all.map((one) => (one.place === from ? { ...one, place: to } : one))); };
export const filesSent = (keys: string[]): void => set(all.filter((one) => !keys.includes(one.key)));

/** Uploads them at once. The answer is how many did not fit into the message any more. */
export function addFiles(projectId: string, place: string, files: File[]): number {
  const taken = files.slice(0, Math.max(0, MOST_FILES - at(all, place).length));
  for (const file of taken) {
    const key = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`, name = nameOf(file), error = tooLarge(file.size);
    set([...all, { key, place, name, size: file.size, ...(error ? { error } : {}) }]);
    if (error) continue;
    const upload = new AbortController();
    onTheWay.set(key, upload);
    api<MessageFile>(`/api/live/projects/${q(projectId)}/message-files?name=${q(name)}`, "POST", file, upload.signal)
      .then((there) => change(key, { file: there }), (err: Error) => change(key, { error: err.message })).finally(() => onTheWay.delete(key));
  }
  return files.length - taken.length;
}
export function removeFile(one: Added): void {
  onTheWay.get(one.key)?.abort();
  filesSent([one.key]);
  if (one.file) void api(`/api/live/message-files/${q(one.file.file_id)}`, "DELETE").catch(() => undefined); // the server drops it by itself after a day
}
