// Folders that come from the desktop: dropped on the application's window, or opened from the file manager's menu. No React here.
import { T } from "./i18n";

declare global { interface Window { bswatArrived?: string[][] } }

/** The window program (`desktop/`) adds the paths to `window.bswatArrived`, then sends this event; it can do no more in the page. */
export const ARRIVED = "bswat-arrived";

/** What arrived last and was not taken yet, once. */
export function takeArrived(from: { bswatArrived?: string[][] } = window): string[] | null {
  const paths = from.bswatArrived?.at(-1);
  from.bswatArrived = [];
  return paths?.length ? paths : null;
}
export const hasArrived = (): boolean => Boolean(window.bswatArrived?.length);

/** What the server says is meant, and what one folder holds. Nothing has been opened. */
export interface Arrived {
  folders: string[]; file: string | null;
  found: { branch: string | null; uncommitted: number; repositories: string[]; error: string | null } | null;
}

/** What is said about one folder that arrived, before anybody opens it. */
export function foundLines({ folders, file, found }: Arrived): { tone: "ok" | "wait" | "bad"; text: string }[] {
  if (!found) return [];
  const lines: ReturnType<typeof foundLines> = [];
  const name = folders[0]!.split(/[\\/]/).filter(Boolean).pop() ?? folders[0]!; // the end of a long path is out of sight in the field
  if (file) lines.push({ tone: "wait", text: T(`${file} 是一个文件，要打开的是它所在的文件夹。想给规划者看的话，在对话框里点回形针，或者直接粘贴。`, `${file} is a file. The folder it lies in is the one to open. To show the file to the orchestrator, use the paper clip in the message box, or paste it there.`) });
  if (found.error) lines.push({ tone: "bad", text: found.error });
  else if (found.branch) lines.push({ tone: "ok", text: T(`${name}：Git 仓库，分支 ${found.branch}`, `${name}: a Git repository, branch ${found.branch}`) });
  else if (!found.repositories.length) lines.push({ tone: "ok", text: T(`${name}：普通文件夹，不是 Git 仓库`, `${name}: a folder, not a Git repository`) });
  if (found.uncommitted) lines.push({ tone: "wait", text: T(`${found.uncommitted} 处还没提交的改动不会带进来`, `${found.uncommitted} uncommitted ${found.uncommitted === 1 ? "change" : "changes"} will not come along`) });
  return lines;
}
