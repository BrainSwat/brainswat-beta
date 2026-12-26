// Pictures and files that go with the next message: the rules, without React; `useFiles.ts` keeps them for the window.
import { T } from "./i18n";
import type { MessageFile, PlannerFiles } from "./types";

export const MOST_FILES = 10, LARGEST = 20 * 1024 * 1024; // the server's own limits, so that nobody waits for a refusal

/** One file in a box: on its way to the server, there (`file`), or refused with a reason. */
export interface Added { key: string; place: string; name: string; size: number; file?: MessageFile; error?: string }

export const at = (all: readonly Added[], place: string): Added[] => all.filter((one) => one.place === place);
/** Every one is there: the message can take them along. */
export const allThere = (some: readonly Added[]): boolean => some.every((one) => one.file);
export const tooLarge = (size: number): string => (size > LARGEST ? T(`超过 ${LARGEST / 1048576} MB，发不了`, `Over ${LARGEST / 1048576} MB, too large to send`) : !size ? T("这个文件是空的", "This file is empty") : "");

/** A pasted screenshot has no name of its own: every browser calls it `image.png`. */
export const nameOf = (file: { name: string }, now = new Date()): string =>
  (/^image\.\w+$/i.test(file.name) ? `${T("截图", "Screenshot")} ${now.toTimeString().slice(0, 8).replaceAll(":", ".")}${file.name.slice(5)}` : file.name) || T("文件", "File");

/** What a paste brings: files, unless there is text as well. A table copied from a spreadsheet is both, and the text is meant. */
export const pasted = (data: { files: FileList | File[]; getData: (type: string) => string }): File[] => (data.getData("text/plain") ? [] : [...data.files]);

/** What a drop brings. A browser gives a folder no content, so it is told apart here. */
export function dropped(data: Pick<DataTransfer, "items" | "files">): { files: File[]; folders: boolean } {
  const items = [...data.items].filter((item) => item.kind === "file");
  const isFolder = items.map((item) => Boolean(item.webkitGetAsEntry?.()?.isDirectory));
  return { files: items.flatMap((item, i) => (isFolder[i] ? [] : item.getAsFile() ?? [])), folders: isFolder.some(Boolean) };
}

/** What there is to say about the files before they are sent. `stops`: they would not get there. */
export function filesNote(some: readonly Added[], to: string | null, planner: string, gets: PlannerFiles | null | undefined): { text: string; stops: boolean } | null {
  if (!some.length) return null;
  if (to) return { stops: true, text: T(`文件只有规划者能看，${to} 收不到。改成发给规划者，或者去掉文件。`, `Only the orchestrator sees files; ${to} would not get them. Send to the orchestrator, or take them out.`) };
  if (gets?.state === "too_old") return { stops: true, text: T("规划者那台电脑上的 BrainSwat 太旧，收不了文件，先更新它。", "BrainSwat on the orchestrator's computer is too old to get files; update it first.") };
  if (gets?.state === "own_session") return { stops: true, text: T("规划者是你自己开的会话，文件送不过去；直接放进那个窗口。", "The orchestrator is a session that you opened yourself, and files do not get there; put them into that window.") };
  if (gets && !gets.pictures && some.some((one) => one.file?.kind === "picture")) return { stops: false, text: T(`不确定 ${planner} 用的模型能不能看图。看不了的话它会告诉你，关键内容最好也写成字。`, `It is not known whether ${planner}'s model can see pictures. It tells you if not; better put what matters into words as well.`) };
  return null;
}
