// Several places in one project: the names of their folders, and what is said about each of them. No React here.
import { T } from "./i18n";
import type { CheckedPlace, DeliveredPlace, ImportJob, JointDelivery, PlaceDelivery, PlannedPlace, Source, SyncedPlace } from "./types";

export const newKey = () => `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
export const isAddress = (place: string) => /^(https?:\/\/|git@|ssh:\/\/)/.test(place);
export const list = (names: string[]) => names.join(T("、", ", "));

/* ---------------- opening ---------------- */

const MAX_NAME = 24;
const RESERVED = /^(con|prn|aux|nul|conin\$|conout\$|(com|lpt)[0-9¹²³])$/i;
/** The name as a file system that ignores case compares it. */
const nameKey = (name: string) => name.normalize("NFC").toLowerCase().normalize("NFC");

/** What the server will refuse in a folder's name, said while it is typed; null when it is fine. */
export function nameProblem(typed: string, others: string[]): string | null {
  const name = typed.normalize("NFC");
  const bad = [...name].find((ch) => '<>:"/\\|?*[]'.includes(ch) || (ch !== " " && /[\p{C}\p{Z}]/u.test(ch)));
  if (!name.trim()) return T("请填写文件夹名", "Enter a folder name");
  if ([...name].length > MAX_NAME) return T(`文件夹名最多 ${MAX_NAME} 个字符`, `A folder name can have at most ${MAX_NAME} characters`);
  if (bad) return T(`文件夹名里不能有“${bad}”`, `A folder name cannot contain “${bad}”`);
  if (/^[ -]|[ .]$/.test(name)) return T("文件夹名不能以空格或“-”开头，也不能以空格或“.”结尾", "A folder name cannot start with a space or “-”, or end with a space or “.”");
  if (RESERVED.test(name.split(".")[0]!.trimEnd()) || /^\.git|^git~\d+$/i.test(name)) return T("这个名字是系统或 Git 保留的，请换一个", "The system or Git reserves this name. Choose another");
  if (others.some((other) => nameKey(other) === nameKey(name))) return T("别的地方已经用了这个名字", "Another place has this name already");
  return null;
}

/** The proposed name, or the next free one like it: every place of a project needs its own. */
export function freeName(proposed: string, others: string[]): string {
  const used = new Set(others.map(nameKey));
  let name = proposed;
  for (let n = 2; used.has(nameKey(name)); n += 1) name = `${[...proposed].slice(0, MAX_NAME - `-${n}`.length).join("").replace(/[ .-]+$/, "")}-${n}`;
  return name;
}

/** One place on the form: what was typed, the name of its folder, and what the server found there. */
export interface Row { key: number; place: string; folder: string; named: boolean; found: CheckedPlace | null }
const where = (found: CheckedPlace | null) => found && (found.url ?? found.path ?? found.place);

/** Why the project cannot be opened with this row as it is; null when it can, or while the row is being looked at. */
export function rowProblem(row: Row, rows: Row[]): string | null {
  if (!row.found) return null;
  if (row.found.error) return row.found.error;
  const before = rows.slice(0, rows.indexOf(row));
  if (before.some((other) => where(other.found) === where(row.found))) return T("这个地方已经在上面了", "This place is listed above already");
  return nameProblem(row.folder, before.map((other) => other.folder));
}
export const canOpen = (rows: Row[]) => rows.length > 1 && rows.every((row) => row.found && !rowProblem(row, rows));

/** The rows with what the server said about some of them. A name the user chose stays. */
export function withFound(rows: Row[], found: Map<number, CheckedPlace>): Row[] {
  const next = [...rows];
  next.forEach((row, i) => {
    const now = found.get(row.key);
    if (now) next[i] = { ...row, found: now, folder: row.named || !now.folder ? row.folder : freeName(now.folder, next.filter((other) => other.key !== row.key).map((other) => other.folder)) };
  });
  return next;
}

/** How far the opening is with one place. */
export function openingLine(job: ImportJob, folder: string): { tone: string; text: string } | null {
  const at = job.sources.find((source) => nameKey(source.folder) === nameKey(folder));
  if (at?.state === "FAILED") return { tone: "bad", text: at.message || T("没有拿到代码", "Its code could not be read") };
  if (!at || job.status === "FAILED") return null;
  return at.state === "READY" ? { tone: "ok", text: T("好了", "Ready") } : at.state === "FETCHING" ? { tone: "run", text: at.message || T("正在拿代码…", "Fetching the code…") }
    : { tone: "idle", text: T("排队中", "Waiting") };
}

/* ---------------- what a place is, and what delivery does there ---------------- */

export const placeOf = (source: Source): string =>
  (source.url ?? source.path ?? "") + (source.node_id ? T(`（在 ${source.node_id} 上）`, ` (on ${source.node_id})`) : "");

/** What delivery does at a place, in a few words. */
export function goesTo(d: PlaceDelivery, node?: string | null): string {
  switch (d.kind) {
    case "pull_request": return d.repository ? T(`开一个合到 ${d.repository} ${d.base ?? ""} 的 PR`, `Pull request into ${d.base ?? "the main branch"} of ${d.repository}`) : T("开一个 PR", "Pull request");
    case "branch": return d.branch ? T(`写到新分支 ${d.branch}`, `New branch ${d.branch}`) : T("写到一个新分支", "New branch");
    case "write_back": return T("把改动写回文件", "Changes are written back to the files");
    case "land": return T(`检查通过后合入 ${d.base ?? "主分支"}`, `Merged into ${d.base ?? "the main branch"} once the checks pass`);
    case "node_export": return T(`送回 ${node ?? "那台电脑"}`, `Taken back to ${node ?? "its computer"}`);
    case "unknown": return T("PR 或新分支，交付时确定", "Pull request or new branch, decided at delivery");
    case "unchanged": return T("没有改动", "Nothing changed");
    default: return T("没有可以交付的地方", "Nowhere to deliver to");
  }
}

// These say how far the work is, not what is wrong with the place.
const LATER = ["no_run", "run_not_finished", "nothing_merged", "busy", "no_code"];
const SAID: Record<string, [string, string]> = {
  pr_off: ["这里关掉了 PR", "Pull requests are switched off here"], no_credential: ["还没有这个网站的登录", "There is no login for its host yet"],
};
/** Why delivery does that here, or why it cannot; "" when there is nothing to add. */
export function whyThere(d: PlaceDelivery): string {
  const code = d.reason_code ?? "";
  if (d.available !== false ? d.kind !== "branch" && d.kind !== "unknown" : LATER.includes(code)) return "";
  return d.available === false && SAID[code] ? T(...SAID[code]) : d.reason ?? "";
}
export const blockedThere = (d: PlaceDelivery) => d.available === false && !LATER.includes(d.reason_code ?? "");

export const changedPlaces = <P extends { kind: PlaceDelivery["kind"] }>(items: P[]): P[] => items.filter((item) => item.kind !== "unchanged");

/** How much goes to a place: "2 commits, 4 files". */
export function amount(item: PlannedPlace): string {
  const parts = [
    item.commits && item.kind !== "write_back" ? T(`${item.commits} 个提交`, `${item.commits} ${item.commits === 1 ? "commit" : "commits"}`) : "",
    item.files ? T(`${item.files} 个文件`, `${item.files} ${item.files === 1 ? "file" : "files"}`) : "",
  ];
  return parts.filter(Boolean).join(T("，", ", "));
}

/* ---------------- a delivery on its way ---------------- */

export const moving = (d: JointDelivery | null): boolean => d !== null && ["PREPARING", "CHECKING", "PUBLISHING"].includes(d.status);

export const stepOf = (status: JointDelivery["status"]): string => ({
  PREPARING: T("正在看每个地方有没有变化…", "Looking at every place first…"), CHECKING: T("正在跑检查…", "Running the checks…"),
  PUBLISHING: T("检查通过，正在交付…", "The checks passed. Delivering…"), PARTIAL: T("只交付了一部分", "Only a part is delivered"),
  DELIVERED: T("全部交付好了", "Everything is delivered"), FAILED: T("没有交付", "Not delivered"), CANCELLED: T("已取消", "Cancelled"),
})[status];

/** Where one place stands in a delivery. */
export function deliveredLine(item: DeliveredPlace, status: JointDelivery["status"]): { tone: string; text: string } {
  const going = ["PREPARING", "CHECKING", "PUBLISHING"].includes(status);
  switch (item.state) {
    case "UNCHANGED": return { tone: "idle", text: T("没有改动", "Nothing changed") };
    case "FAILED": return { tone: "bad", text: item.error || T("没有交付", "Not delivered") };
    case "PUSHED": return { tone: going ? "run" : "wait", text: T(`分支 ${item.head_branch ?? ""} 已推送，PR 还没开`, `Branch ${item.head_branch ?? ""} is there; its pull request is not open yet`) };
    case "DONE": return { tone: "ok", text: item.kind === "write_back" ? T("改动已写回文件", "Changes are written back to the files")
      : item.pr_number ? T("PR 已开出", "Pull request opened") : T(`已写到分支 ${item.head_branch ?? ""}`, `On branch ${item.head_branch ?? ""}`) };
    default: return status === "PUBLISHING" ? { tone: "run", text: T("等着交付", "Waiting") } : { tone: "idle", text: going ? T("等检查通过", "Waits for the checks") : T("没有交付", "Not delivered") };
  }
}

/** What stays where it is, whatever happens to the rest. */
export const outAlready = (d: JointDelivery): string[] => d.items.filter((item) => item.state === "DONE" || item.state === "PUSHED").map((item) => item.folder);

/* ---------------- newest code ---------------- */

/** What is new at a place, and what the server adds to that. A plain folder has files, not commits. */
export function syncLine(place: SyncedPlace, plain = false): string {
  if (place.message && place.new_commits == null && place.changed == null) return place.message;
  return [newThere(place, plain), place.message].filter(Boolean).join(" · ");
}
function newThere(place: SyncedPlace, plain: boolean): string {
  if (place.new_commits && !plain) return T(`${place.new_commits} 个新提交`, `${place.new_commits} new ${place.new_commits === 1 ? "commit" : "commits"}`);
  if (place.changed || place.new_commits) return T("文件有变化", "Files changed");
  return place.new_commits === 0 || place.changed === false ? T("已是最新", "Up to date") : T("拿的时候才知道", "Known once it is fetched");
}
export const broughtIn = (places: SyncedPlace[]) => places.filter((place) => place.new_commits || place.changed).map((place) => place.folder);
