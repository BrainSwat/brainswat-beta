/// <reference types="vite/client" />
import { expect, it } from "vitest";

const named = (files: Record<string, unknown>) => new Map(Object.entries(files).map(([path, text]) => [path.slice(2), String(text)]));
const css = named(import.meta.glob("./*.css", { query: "?raw", import: "default", eager: true }));
const code = named(import.meta.glob("./*.tsx", { query: "?raw", import: "default", eager: true }));
const read = (name: string) => css.get(name) ?? code.get(name)!;
const sheets = [...css.keys()].filter((name) => name !== "tokens.css");
const views = [...code.keys()];
const found = (names: string[], what: RegExp) => names.flatMap((name) => [...read(name).matchAll(what)].map((m) => `${name}: ${m[0]}`));

// One look in every window: a size, a colour or a corner that a sheet needs is given a name in tokens.css first.
it("the style sheets name no size of letters, colour or corner of their own", () => {
  expect(sheets.length).toBeGreaterThan(5);
  expect(sheets.filter((name) => !read(name).includes("var(--"))).toEqual([]); // they were really read
  expect(found(sheets, /font(-size)?:[^;}]*\dpx[^;}]*/g)).toEqual([]);
  expect(found(sheets, /:[^{};]*(#[0-9a-f]{3,8}\b|\b(rgb|hsl)a?\()(?=[^{}]*[;}])/g)).toEqual([]);
  expect(found(sheets, /border-radius:[^;}]*[1-9]\d*px[^;}]*/g)).toEqual([]);
});
it("every name a sheet uses is there", () => {
  const all = ["tokens.css", ...sheets, ...views].map(read).join("\n");
  const known = new Set([...all.matchAll(/(--[\w-]+)"?\]?(?: as string)?:/g)].map((m) => m[1]!));
  const used = sheets.flatMap((name) => [...read(name).matchAll(/var\((--[\w-]+)\)/g)].map((m) => m[1]!));
  const fromBaseUi = ["--available-height", "--anchor-width", "--transform-origin"];
  expect([...new Set(used)].filter((name) => !known.has(name) && !fromBaseUi.includes(name))).toEqual([]);
});
it("choices and questions use the workbench's own controls", () => {
  expect(found(views, /<select[ >]|window\.(confirm|alert|prompt)\(/g)).toEqual([]);
});
