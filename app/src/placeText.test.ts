import { beforeAll, describe, expect, it, vi } from "vitest";
import type { CheckedPlace, ImportJob, JointDelivery, PullRequestSettings } from "./types";

vi.hoisted(() => {
  const kept = new Map<string, string>([["bswat-lang", "en"]]);
  Object.assign(globalThis, { localStorage: { getItem: (k: string) => kept.get(k) ?? null }, navigator: { language: "en", userAgent: "", platform: "" } });
});
let say: typeof import("./placeText");
let sources: typeof import("./Sources");
beforeAll(async () => { say = await import("./placeText"); sources = await import("./Sources"); });

const found = (path: string, more: Partial<CheckedPlace> = {}): CheckedPlace => ({ place: path, kind: "git_dir", path, folder: path.split("/").pop()!, branch: "main", warnings: [], error: null, ...more });
const row = (key: number, folder: string, at: CheckedPlace | null, named = false) => ({ key, place: at?.place ?? "", folder, named, found: at });

describe("folder names", () => {
  it("refuses what the server refuses", () => {
    for (const fine of ["api", "前端", "a b", "v1.2", "com", "console", "x".repeat(24)]) expect(say.nameProblem(fine, [])).toBeNull();
    for (const bad of ["", " ", "x".repeat(25), "a/b", "a\\b", "a:b", "a[1]", "a\tb", "a\u00a0b", "-a", " a", "a ", "a.", ".git", ".gitignore", "GIT~1", "con", "Aux.txt", "com1", "LPT¹", "nul .x"]) expect(say.nameProblem(bad, []), bad).not.toBeNull();
    expect(say.nameProblem("API", ["api"])).toContain("already");
    expect(say.nameProblem("e\u0301", ["\u00e9"])).toContain("already");
  });
  it("proposes the next free name, no longer than allowed", () => {
    expect(say.freeName("api", ["web"])).toBe("api");
    expect(say.freeName("api", ["API", "api-2"])).toBe("api-3");
    expect(say.freeName("x".repeat(24), ["x".repeat(24)])).toBe(`${"x".repeat(22)}-2`);
  });
});

describe("places on the form", () => {
  it("gives every place a name of its own and keeps the one the user typed", () => {
    const rows = say.withFound([row(1, "mine", null, true), row(2, "", null), row(3, "", null)],
      new Map([[1, found("/a/api")], [2, found("/b/api")], [3, found("/c/api")]]));
    expect(rows.map((r) => r.folder)).toEqual(["mine", "api", "api-2"]);
    expect(say.canOpen(rows)).toBe(true);
  });
  it("opens only when every place was looked at and is fine", () => {
    const [a, b] = [row(1, "a", found("/a")), row(2, "b", found("/b"))];
    expect(say.canOpen([a])).toBe(false);
    expect(say.canOpen([a, row(2, "", null)])).toBe(false);
    expect(say.canOpen([a, row(2, "b", found("/b", { error: "It has no commits yet" }))])).toBe(false);
    expect(say.rowProblem(b, [a, b])).toBeNull();
    const twice = row(3, "c", found("/a"));
    expect(say.rowProblem(twice, [a, b, twice])).toContain("listed above");
    expect(say.rowProblem(a, [a, b, twice])).toBeNull(); // the later one is the one to change
  });
  it("says how far each place is, and only where it failed once the opening ended", () => {
    const job = (status: ImportJob["status"], state: ImportJob["sources"][number]["state"], message: string | null = null): ImportJob =>
      ({ job_id: "j", status, message: null, sources: [{ folder: "Api", state, message }] });
    expect(["WAITING", "FETCHING", "READY"].map((s) => say.openingLine(job("RUNNING", s as "WAITING"), "Api")?.tone)).toEqual(["idle", "run", "ok"]);
    expect(say.openingLine(job("FAILED", "FAILED", "The login expired"), "Api")).toEqual({ tone: "bad", text: "The login expired" });
    expect(say.openingLine(job("FAILED", "READY"), "Api")).toBeNull();
    expect(say.openingLine(job("RUNNING", "READY"), "web")).toBeNull();
  });
});

describe("what delivery does at a place", () => {
  it("names the target, and adds a reason only where it tells something", () => {
    const pr = { kind: "pull_request", available: true, repository: "o/api", base: "main", reason_code: "pull_request", reason: "Opens a pull request in o/api" } as const;
    expect([say.goesTo(pr), say.whyThere(pr)]).toEqual(["Pull request into main of o/api", ""]);
    const branch = { kind: "branch", available: true, branch: "bswat/shop", reason_code: "not_connected", reason: "GitHub is not connected, so it gets a new branch" } as const;
    expect([say.goesTo(branch), say.whyThere(branch), say.blockedThere(branch)]).toEqual(["New branch bswat/shop", branch.reason, false]);
    const gone = { kind: "write_back", available: false, reason_code: "missing", reason: "The folder is not there: /x" } as const;
    expect([say.whyThere(gone), say.blockedThere(gone)]).toEqual([gone.reason, true]);
    const early = { ...pr, available: false, reason_code: "no_run", reason: "No finished run has merged work yet." }; // how far the work is, not the place
    expect([say.whyThere(early), say.blockedThere(early)]).toEqual(["", false]);
  });
  it("leaves unchanged places out of the count and says how much goes where", () => {
    const item = (folder: string, kind: "branch" | "write_back" | "unchanged", more = {}) => ({ source_id: folder, folder, kind, ...more });
    expect(say.changedPlaces([item("a", "branch"), item("b", "unchanged"), item("c", "write_back")]).map((i) => i.folder)).toEqual(["a", "c"]);
    expect(say.amount(item("a", "branch", { commits: 1, files: 4 }))).toBe("1 commit, 4 files");
    expect(say.amount(item("c", "write_back", { commits: 3, files: 1 }))).toBe("1 file");
  });
  it("tells delivered, half-way and failed places apart", () => {
    const item = (state: string, more = {}) => ({ source_id: "s", folder: "api", state, kind: "pull_request", head_branch: "bswat/shop", pr_number: null, pr_url: null, error: null, ...more }) as JointDelivery["items"][number];
    const tone = (state: string, status: string, more = {}) => say.deliveredLine(item(state, more), status as JointDelivery["status"]).tone;
    expect(tone("PENDING", "CHECKING")).toBe("idle");
    expect(tone("PENDING", "PUBLISHING")).toBe("run");
    expect(say.deliveredLine(item("PENDING"), "PARTIAL").text).toBe("Not delivered");
    expect([tone("PUSHED", "PUBLISHING"), tone("PUSHED", "PARTIAL")]).toEqual(["run", "wait"]);
    expect(say.deliveredLine(item("FAILED", { error: "The login expired" }), "PARTIAL")).toEqual({ tone: "bad", text: "The login expired" });
    expect(say.deliveredLine(item("DONE", { pr_number: 12 }), "DELIVERED").text).toBe("Pull request opened");
    expect(say.deliveredLine(item("DONE", { kind: "branch" }), "DELIVERED").text).toBe("On branch bswat/shop");
    const half = { delivery_id: "d", status: "PARTIAL", message: null, can_retry: true, can_cancel: true, items: [item("DONE"), { ...item("PUSHED"), folder: "web" }, { ...item("FAILED"), folder: "docs" }] } as JointDelivery;
    expect([say.outAlready(half), say.moving(half), say.moving({ ...half, status: "PREPARING" })]).toEqual([["api", "web"], false, true]);
  });
});

it("says what the newest code would bring from each place", () => {
  const place = (more: object) => ({ source_id: "s", folder: "api", ...more });
  expect([{ new_commits: 1 }, { new_commits: 0 }, { changed: true }, { changed: false }, {}, { state: "FAILED", new_commits: null, changed: null, message: "The login expired" }, { new_commits: 2, message: "Earlier commits were rewritten" }].map((p) => say.syncLine(place(p))))
    .toEqual(["1 new commit", "Up to date", "Files changed", "Up to date", "Known once it is fetched", "The login expired", "2 new commits · Earlier commits were rewritten"]);
  expect(say.syncLine(place({ new_commits: 1, changed: true }), true)).toBe("Files changed");
  expect(say.broughtIn([place({ new_commits: 2 }), { ...place({ new_commits: 0 }), folder: "b" }, { ...place({ changed: true }), folder: "docs" }])).toEqual(["api", "docs"]);
});

it("sends pull-request settings without a token, and a repository only where it is a choice", () => {
  const pr = (from_upstream: boolean): PullRequestSettings => ({
    github_pr: { enabled: true, auto: false, repository: "", token_ref_configured: true }, credential: null,
    target: { available: true, reason: null, from_upstream, host: "github.com", repository: "o/r", base: "main" } });
  expect(sources.settingsBody(pr(true), true, true, "x/y")).toEqual({ enabled: true, auto: true });
  expect(sources.settingsBody(pr(false), false, false, " x/y ")).toEqual({ enabled: false, auto: false, repository: "x/y" });
});
