import { beforeAll, expect, it, vi } from "vitest";
import type { Box } from "./sequence";

vi.stubGlobal("localStorage", { getItem: () => "en", setItem: () => undefined });
vi.stubGlobal("window", { addEventListener: () => undefined });
let b: typeof import("./Bin");
beforeAll(async () => { b = await import("./Bin"); });

const card = (x: number, y: number, k = 1): Box => ({ x, y, w: 264 * k, h: 120 * k });
const far = card(500, 100);

it("stands at the lower left, above what lies over the canvas there", () => {
  expect(b.binBox(800, 0)).toEqual({ x: 12, y: 716, w: 72, h: 72 });
  expect(b.binBox(800, 44)).toEqual(b.binBox(800, 0)); // that is only the row of the zoom, which steps aside
  expect(b.binBox(800, 200)).toEqual({ x: 12, y: 560, w: 72, h: 72 });
});
it("counts the pointer on it and close by", () => {
  const bin = b.binBox(800, 44);
  expect(b.overBin(bin, { x: 48, y: 752 }, far)).toBe(true);
  expect(b.overBin(bin, { x: 110, y: 690 }, far)).toBe(true);
  expect(b.overBin(bin, { x: 130, y: 752 }, far)).toBe(false);
  expect(b.overBin(bin, { x: 48, y: 670 }, far)).toBe(false);
});
it("counts a card that lies on it, wherever it is held", () => {
  const bin = b.binBox(800, 44);
  expect(b.overBin(bin, { x: 250, y: 700 }, card(0, 680))).toBe(true);
  expect(b.overBin(bin, { x: 300, y: 700 }, card(60, 680))).toBe(false); // only its corner
});
it("a card picked up where the bin comes up has to leave first", () => {
  const bin = b.binBox(800, 44);
  const from = { x: 60, y: 740 };
  const watch = b.binWatch(bin, from, card(20, 700));
  expect(watch({ x: 80, y: 745 }, card(40, 705))).toBe(false);
  expect(watch({ x: 400, y: 400 }, card(360, 360))).toBe(false);
  expect(watch(from, card(20, 700))).toBe(true);
});
it("a card from elsewhere counts at once, and no more when it leaves", () => {
  const watch = b.binWatch(b.binBox(800, 44), { x: 520, y: 120 }, far);
  expect(watch({ x: 48, y: 752 }, card(28, 732))).toBe(true);
  expect(watch({ x: 300, y: 500 }, card(280, 480))).toBe(false);
});
