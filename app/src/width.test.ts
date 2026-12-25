import { describe, expect, test } from "vitest";
import { MIDDLE, SIDE, TALK, coverAt, pageClass, roomForTwo, within } from "./width";

describe("the widths of the columns", () => {
  test("a width is kept within the limits, and nothing is made of what is no width", () => {
    expect(within("300", SIDE)).toBe(300);
    expect(within("20", SIDE)).toBe(180);
    expect(within("9000", TALK)).toBe(640);
    for (const none of [null, "", "wide", "NaN", "Infinity"]) expect(within(none, TALK)).toBeNull();
  });
  test("two tabs beside each other need room for both", () => {
    expect(roomForTwo(1500, SIDE.rail, 392)).toBe(true);
    expect(roomForTwo(1300, SIDE.rail, 640)).toBe(false); // the conversation was pulled wide
    expect(roomForTwo(1300, SIDE.rail, 0)).toBe(true); // it was folded away
  });
  test("a column covers the rest only well past its widest", () => {
    expect(coverAt(640, 1368)).toBe(1004);
    expect(coverAt(580, 940)).toBe(760); // the middle keeps its smallest width, so the column stops before 640
  });
  test("a phone keeps the project's name in its header, folded sidebar or not", () => {
    expect([pageClass(true, true, true), pageClass(true, false, true), pageClass(false, false, false)]).toEqual(["", "shut", "bareapp"]);
  });
  test("the smallest window with columns holds the smallest of each", () => {
    expect(SIDE.min + MIDDLE + TALK.min + 8).toBeLessThanOrEqual(900);
  });
});
