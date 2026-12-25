import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { Choice, Dial, nearest, next } from "./Dial";

vi.hoisted(() => { Object.assign(globalThis, { localStorage: { getItem: () => "en", setItem: () => undefined }, navigator: { language: "en", userAgent: "", platform: "" } }); });
const stops = [{ value: "a", name: "A", hint: "first" }, { value: "b", name: "B", no: "not here" }, { value: "c", name: "C", warn: true }];
const draw = (value: string, more = {}) => renderToStaticMarkup(createElement(Dial, { label: "Level", stops, value, onPick: () => undefined, ...more }));

describe("a dial", () => {
  it("picks the stop nearest to the pointer, also from beyond its ends", () => {
    expect([-50, 0, 24, 26, 99, 400].map((x) => nearest(x, 0, 100, 3))).toEqual([0, 0, 0, 1, 2, 2]);
    expect([nearest(10, 0, 0, 3), nearest(10, 0, 100, 1)]).toEqual([0, 0]);
  });
  it("goes past a stop that cannot be picked with the keys, and stays at the ends", () => {
    expect([next(stops, 0, 1), next(stops, 2, -1), next(stops, 2, 1), next(stops, 0, -1)]).toEqual([2, 0, 2, 0]);
  });
  it("says where it stands, which stops are closed and why, and warns at a level to think twice about", () => {
    const at = draw("c");
    expect(at).toContain('aria-checked="true" aria-label="C"');
    expect(at).toMatch(/aria-checked="false" aria-label="B[，,] ?not here" aria-disabled="true"/);
    expect(at).toContain('class="dial warn"');
  });
  it("nothing chosen is no level: no stop is on, and a chosen one can be given up", () => {
    const rest = { value: "", name: "Default", hint: "its own" };
    expect(draw("", { rest })).not.toContain('aria-checked="true"');
    expect(draw("", { rest })).toContain("its own");
    expect([draw("", { rest }), draw("a", { rest })].map((html) => html.includes("dialrest"))).toEqual([false, true]);
  });
});

describe("a choice between named things", () => {
  const html = renderToStaticMarkup(createElement(Choice, { label: "Who", stops, value: "a", onPick: () => undefined }));
  it("shows all of them, and says below what the chosen one means", () => {
    expect([...html.matchAll(/aria-pressed="(\w+)"/g)].map((m) => m[1])).toEqual(["true", "false", "false"]);
    expect(html).toContain('<p class="on">first</p>');
    expect(html.match(/<p class="on">/g)).toHaveLength(1);
  });
});
