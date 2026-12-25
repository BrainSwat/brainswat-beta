// What a path's ending says about a file, before anything of it is read. The suffixes are those of ma_core/file_preview.py.
export type Look = "image" | "audio" | "video" | "page" | "pdf" | "office" | "text" | "other";
const KINDS: [Look, RegExp][] = [
  ["image", /\.(png|jpe?g|gif|webp|avif|bmp|ico|svg)$/i], ["audio", /\.(mp3|wav|og[ga]|m4a|flac|aac)$/i], ["video", /\.(mp4|m4v|webm|mov|ogv)$/i],
  ["page", /\.html?$/i], ["pdf", /\.pdf$/i], ["office", /\.(docx?|xlsx?|pptx?|od[tsp]|rtf)$/i], ["text", /\.(md|markdown)$/i],
];
export const lookOf = (path: string): Look => KINDS.find(([, ends]) => ends.test(path))?.[0] ?? "other";
/** Whether there is more to see than its text; for deciding what is worth a preview button. */
export const canShow = (path: string): boolean => lookOf(path) !== "other";
/** What goes on by itself, unseen: a page's scripts, sound, a film. Out of sight it is put away and starts anew. */
export const plays = (path: string): boolean => ["page", "audio", "video"].includes(lookOf(path));
export const nameOf = (path: string): string => path.slice(path.lastIndexOf("/") + 1);
