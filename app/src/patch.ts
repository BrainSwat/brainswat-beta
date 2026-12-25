// What a patch needs before it can be drawn, and how its files are listed. No React.
import type { FileDiff } from "./types";

const HUNK = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)$/;
/** Whether there are lines to draw: a rename, a picture or a file that is only empty has none. */
export const hasLines = (patch: string): boolean => /^@@ /m.test(patch);

/** The same patch with every hunk's header counting the lines that are really there: one that was cut off for its size promises more,
 *  and its last line may be half a line. */
export function wholePatch(patch: string, cut: boolean): string {
  const lines = patch.replace(/\n$/, "").split("\n");
  if (cut) lines.pop();
  const first = lines.findIndex((line) => HUNK.test(line));
  if (first < 0) return patch;
  const out = lines.slice(0, first);
  for (let i = first; i < lines.length;) {
    const [, from, to, rest] = HUNK.exec(lines[i]!)!;
    let end = i + 1, old = 0, now = 0;
    // A line of the text always begins with a sign, so a header cannot be mistaken for one.
    for (; end < lines.length && !HUNK.test(lines[end]!); end += 1) {
      const sign = lines[end]![0];
      if (sign !== "+" && sign !== "\\") old += 1;
      if (sign !== "-" && sign !== "\\") now += 1;
    }
    if (old || now) out.push(`@@ -${from},${old} +${to},${now} @@${rest}`, ...lines.slice(i + 1, end));
    i = end;
  }
  return out.join("\n") + "\n";
}

export interface FileGroup { id: string; title: string | null; files: FileDiff[] }
/** The files under the tasks that changed them; one that several changed stands under each. What no task names comes last. */
export function byTask(files: FileDiff[], tasks: { task_id: string; title: string; files: string[] }[] | undefined): FileGroup[] {
  if (!tasks?.length) return [{ id: "", title: null, files }];
  const groups = tasks.map((t): FileGroup => ({ id: t.task_id, title: t.title, files: t.files.flatMap((path) => files.find((f) => f.path === path) ?? []) })).filter((g) => g.files.length);
  const named = new Set(groups.flatMap((g) => g.files));
  const rest = files.filter((f) => !named.has(f));
  return rest.length ? [...groups, { id: "", title: null, files: rest }] : groups;
}

export const sums = (files: FileDiff[]): { add: number; del: number } => files.reduce((n, f) => ({ add: n.add + f.additions, del: n.del + f.deletions }), { add: 0, del: 0 });
