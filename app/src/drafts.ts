// What was typed and not sent: one text for each place that has a box to write in. The rules, without React; `useDraft.ts` keeps them for the window.

/** The conversation a box belongs to, or null for the empty new one of its project. No two boxes share a place: IDs hold no slash. */
export const placeOf = (projectId: string, conversationId: string | null): string => (conversationId ? `${projectId}/talk/${conversationId}` : `${projectId}/new`);
/** A task that is open as a conversation of its own. */
export const taskPlace = (projectId: string, taskId: string): string => `${projectId}/task/${taskId}`;

/** By place, the one written in last at the end. */
export type Drafts = readonly (readonly [place: string, text: string])[];
export const MOST = 40; // so many places; the one left alone longest goes first
export const LONGEST = 50_000; // characters; the server takes less. A longer one is kept until the page is loaded again: cut, it would look whole

export const draftAt = (all: Drafts, place: string): string => all.find(([at]) => at === place)?.[1] ?? "";

export function write(all: Drafts, place: string, text: string): Drafts {
  if (draftAt(all, place) === text) return all;
  const others = all.filter(([at]) => at !== place);
  return text ? [...others, [place, text] as const].slice(-MOST) : others;
}

/** `text` has arrived. What was typed behind it meanwhile stays; so does a text that was changed into another one. */
export function sent(all: Drafts, place: string, text: string): Drafts {
  const now = draftAt(all, place).trimStart();
  if (!now.startsWith(text)) return all;
  const rest = now.slice(text.length);
  return !rest || /^\s/.test(rest) ? write(all, place, rest.trimStart()) : all;
}

/** The conversation got its ID while its first message was on the way, and that did not arrive: the text goes along. */
export const move = (all: Drafts, from: string, to: string): Drafts => (from === to || !draftAt(all, from) ? all : write(write(all, to, draftAt(all, from)), from, ""));

export const pack = (all: Drafts): string => JSON.stringify(all.filter(([, text]) => text.length <= LONGEST));
export function unpack(raw: string | null): Drafts {
  try {
    const found: unknown = JSON.parse(raw ?? "[]");
    return Array.isArray(found) ? found.filter((d): d is [string, string] => Array.isArray(d) && d.length === 2 && d.every((x) => typeof x === "string" && x)).slice(-MOST) : [];
  } catch { return []; }
}

const keys = new Map<string, string>();
/** The same words sent again after a lost answer are one message: they go under the same key until they have arrived. */
export function keyFor(what: string): string {
  const key = keys.get(what) ?? `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  keys.set(what, key);
  return key;
}
export const arrived = (what: string): void => void keys.delete(what);
