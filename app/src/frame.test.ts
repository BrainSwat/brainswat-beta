import { expect, it } from "vitest";
import { shellOf } from "./frame";
import buttons from "../../desktop/src/buttons.rs?raw";
import starting from "../../desktop/web/index.html?raw";
import sheet from "./window.css?raw";

it("only the window program is one", () => {
  expect([undefined, null, "", "linux", {}, "windows", "macos"].map(shellOf)).toEqual([null, null, null, null, null, "windows", "macos"]);
});

// The program lays a window over the buttons and answers for them: where they differ, a click beside the cross would close the window.
it("the page draws the buttons as large as the program answers for", () => {
  const [width, height] = ["WIDTH", "HEIGHT"].map((name) => Number(new RegExp(`const ${name}: f64 = ([\\d.]+);`).exec(buttons)![1]));
  const drawn = /\.caption i ?\{[^}]*?width: ?(\d+)px; ?height: ?(\d+)px/;
  for (const text of [sheet, starting]) expect(drawn.exec(text)?.slice(1).map(Number)).toEqual([width, height]);
  const words = [...buttons.matchAll(/=> "(min|max|close)"/g)].flatMap((m) => [`${m[1]}-hot`, `${m[1]}-down`]);
  expect(words).toHaveLength(6);
  for (const text of [sheet, starting]) for (const word of [...words, "maximised", "away"]) expect(text).toContain(`[data-window~=${word}]`);
});

// In a browser the workbench looks as it did: each rule asks for the program, or is for something only drawn in it.
it("nothing in window.css applies in a browser", () => {
  const rules = sheet.replace(/\/\*[\s\S]*?\*\//g, "").replace(/@(media|container)[^{]*\{/g, "");
  const heads = [...rules.matchAll(/([^{}]+)\{[^{}]*\}/g)].map((m) => m[1]!.trim());
  expect(heads.length).toBeGreaterThan(30);
  // parts at the top level only: the commas inside :is() are not between selectors
  const parts = heads.flatMap((head) => head.replace(/\((?:[^()]|\([^()]*\))*\)/g, "()").split(","));
  expect(parts.filter((part) => !/^\s*(\[data-(shell|window)|\.caption|\.hold|\.max)/.test(part))).toEqual([]);
});
