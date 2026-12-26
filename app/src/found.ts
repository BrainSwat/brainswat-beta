// Finding what was said, and going to it. The server finds; here is what the page does with a hit. No React.

/** One thing that was said, and where the conversation has it: a message, or an event of a batch. */
export interface Said { conversation_id: string; message_id: string | null; seq: number | null; at: string; mine: boolean; text: string; title: string; archived: boolean }
export interface Found { conversations: { conversation_id: string; title: string; archived: boolean; at: string }[]; said: Said[]; more: boolean; files: string[] }

/** To be brought into sight once the whole conversation is there; `words` are what was searched for. */
export interface Sought { hit: Said; words: string[] }

/** As the server takes them apart. */
export const wordsOf = (text: string): string[] => [...new Set(text.split(/\s+/).filter(Boolean))].slice(0, 8);

/** What to mark in `text`: the words as they were typed when they stand together there, otherwise each of them. */
const sharp = (low: string, words: string[]) => { const whole = words.join(" ").toLowerCase(); return whole && low.includes(whole) ? [whole] : words.map((word) => word.toLowerCase()); };

/** `text` in pieces, those that match marked. */
export function marked(text: string, words: string[]): { text: string; hit: boolean }[] {
  const low = text.toLowerCase();
  if (low.length !== text.length) return [{ text, hit: false }]; // a letter that changes its length: places would not fit
  const pieces: { text: string; hit: boolean }[] = [];
  words = sharp(low, words);
  for (let at = 0; at < text.length;) {
    const next = words.flatMap((word) => { const from = low.indexOf(word, at); return from < 0 ? [] : [{ from, to: from + word.length }]; })
      .sort((a, b) => a.from - b.from || b.to - a.to)[0];
    if (!next) { pieces.push({ text: text.slice(at), hit: false }); break; }
    if (next.from > at) pieces.push({ text: text.slice(at, next.from), hit: false });
    pieces.push({ text: text.slice(next.from, next.to), hit: true });
    at = next.to;
  }
  return pieces;
}

/** Whether the talk goes on following its newest entry after it was scrolled from `was` to `now`. Only going up leaves it: what
 *  arrives makes the talk longer, and the event of the last scrolling may come only after that. */
export function follows(before: boolean, was: number, now: { scrollTop: number; scrollHeight: number; clientHeight: number }): boolean {
  return now.scrollHeight - now.scrollTop - now.clientHeight < 60 || (before && now.scrollTop >= was);
}

let away: ReturnType<typeof setTimeout>;
/** Puts the words in `el` a third down in `log`, and marks them for a while. Text split by formatting may hold none whole: then `el` itself. */
export function bring(log: HTMLElement, el: Element, words: string[]): void {
  const ranges: Range[] = [];
  words = sharp(el.textContent!.toLowerCase(), words);
  const texts = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
  while (texts.nextNode()) {
    const node = texts.currentNode, low = node.textContent!.toLowerCase();
    if (low.length !== node.textContent!.length) continue;
    for (const word of words) for (let at = low.indexOf(word); at >= 0; at = low.indexOf(word, at + word.length)) {
      const range = new Range();
      range.setStart(node, at);
      range.setEnd(node, at + word.length);
      ranges.push(range);
    }
  }
  const first = ranges.sort((a, b) => a.compareBoundaryPoints(Range.START_TO_START, b))[0] ?? el;
  log.scrollTop += first.getBoundingClientRect().top - log.getBoundingClientRect().top - log.clientHeight / 3;
  if (!CSS.highlights) return; // an older browser shows the place without the mark
  CSS.highlights.set("sought", new Highlight(...ranges));
  clearTimeout(away);
  away = setTimeout(() => CSS.highlights.delete("sought"), 8000);
}
