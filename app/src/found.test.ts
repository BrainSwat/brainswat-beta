import { expect, it } from "vitest";
import { follows, marked, wordsOf } from "./found";

const shown = (text: string, search: string) => marked(text, wordsOf(search)).map((p) => (p.hit ? `[${p.text}]` : p.text)).join("");

it("every word that was searched for is marked, in any case", () => {
  expect(shown("Export rows, then CHECK the export", " check  export ")).toBe("[Export] rows, then [CHECK] the [export]");
  expect(shown("先算折扣再取整", "折扣")).toBe("先算[折扣]再取整");
  expect(shown("line 40 of 400, a line", "line 40")).toBe("[line 40] of 400, a line");
  expect(shown("aaa", "a aa")).toBe("[aa][a]");
  expect(shown("nothing", "x")).toBe("nothing");
  expect(marked("", ["x"])).toEqual([]);
  expect(shown("nothing", "")).toBe("nothing");
});

// B204: 250 entries come in two batches. The page scrolls to the end after the first; the second is there before that scroll's event.
it("a talk that grew while its scroll event was on the way still follows its newest entry", () => {
  const height = 600;
  expect(follows(true, 9400, { scrollTop: 9400, scrollHeight: 24_000, clientHeight: height })).toBe(true);
  expect(follows(true, 9400, { scrollTop: 9300, scrollHeight: 24_000, clientHeight: height })).toBe(false); // somebody went up
  expect(follows(false, 9300, { scrollTop: 9350, scrollHeight: 24_000, clientHeight: height })).toBe(false); // down, but not to the end
  expect(follows(false, 9300, { scrollTop: 23_380, scrollHeight: 24_000, clientHeight: height })).toBe(true);
  expect(follows(true, 9400, { scrollTop: 0, scrollHeight: 500, clientHeight: height })).toBe(true); // another, shorter talk
});
