import { parsePatchFiles } from "@pierre/diffs";
import { expect, it, vi } from "vitest";
import { byTask, hasLines, sums, wholePatch } from "./patch";
import type { FileDiff } from "./types";

vi.hoisted(() => { Object.assign(globalThis, { navigator: { userAgent: "", platform: "" } }); });

const head = "diff --git a/q.sql b/q.sql\nindex 1..2 100644\n--- a/q.sql\n+++ b/q.sql\n";
const read = (patch: string) => parsePatchFiles(patch).flatMap((p) => p.files);

it("a removed comment that looks like the head of a patch stays a line", () => {
  const patch = head + "@@ -1,3 +1,3 @@\n select 1;\n--- the old limit\n+++ counter\n-rename it\n+done\n";
  expect(wholePatch(patch, false)).toBe(patch);
  expect(read(patch)[0]!.deletionLines.join("")).toContain("-- the old limit");
});
it("what was cut off for its size is counted again, without the half line it ends with", () => {
  const whole = wholePatch(head + "@@ -1,90 +1,91 @@ def f():\n a\n-b\n+c\n+d\n+half a li", true);
  expect(whole).toBe(head + "@@ -1,2 +1,3 @@ def f():\n a\n-b\n+c\n+d\n");
  expect(read(whole)[0]!.additionLines).toHaveLength(3);
  expect(wholePatch(head + "@@ -1,2 +1,2 @@\n a\n-b\n+c\n@@ -40,3 +40,3 @@", true)).toBe(head + "@@ -1,2 +1,2 @@\n a\n-b\n+c\n");
});
it("an editor's empty context line counts on both sides, a missing last newline on neither", () => {
  expect(wholePatch(head + "@@ -1,9 +1,9 @@\n\n-b\n\\ No newline at end of file\n+c\n", false)).toBe(head + "@@ -1,2 +1,2 @@\n\n-b\n\\ No newline at end of file\n+c\n");
});
it("a rename or a picture has no lines to draw", () => {
  expect(hasLines("diff --git a/a b/b\nsimilarity index 100%\nrename from a\nrename to b\n")).toBe(false);
  expect(hasLines("")).toBe(false);
  expect(hasLines(head + "@@ -1 +1 @@\n-a\n+b\n")).toBe(true);
});
it("a file stands under every task that changed it, and what no task names comes last", () => {
  const file = (path: string): FileDiff => ({ path, old_path: path, status: "M", additions: 2, deletions: 1, patch: "", truncated: false });
  const files = [file("a"), file("b"), file("c")];
  const groups = byTask(files, [{ task_id: "1", title: "One", files: ["a", "b"] }, { task_id: "2", title: "Two", files: ["b", "gone"] }, { task_id: "3", title: "Three", files: [] }]);
  expect(groups.map((g) => [g.title, g.files.map((f) => f.path)])).toEqual([["One", ["a", "b"]], ["Two", ["b"]], [null, ["c"]]]);
  expect(byTask(files, undefined)).toHaveLength(1);
  expect(sums(files)).toEqual({ add: 6, del: 3 });
});
