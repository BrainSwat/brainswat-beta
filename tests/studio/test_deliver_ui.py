"""B135: the one "Deliver" action in the project inspector: its sentence comes from the Broker's delivery route, its
click confirms that sentence and calls the route of its kind, and it is disabled with the reason when it cannot."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
JS_DIR = STUDIO_STATIC / "js"


def _run_node(body_js: str) -> dict:
    files = [
        str(JS_DIR / name)
        for name in ("i18n.js", "core.js", "live.js", "live-task.js", "canvas.js", "cards.js", "project-dialog.js", "deliver.js", "baseline-sync.js", "inspector.js", "prompt-editor.js", "inspector-cards.js")
    ]
    run_js = f"globalThis.__run = async () => {{\n{body_js}\n}};"
    script = f"""
const fs = require("fs"), vm = require("vm");
const elements = new Map();
function makeEl(id) {{
  if (!elements.has(id)) {{
    const classes = new Set(), attrs = {{}}, listeners = {{}};
    elements.set(id, {{
      id, innerHTML: "", textContent: "", title: "", value: "", disabled: false, dataset: {{}},
      style: {{ setProperty: () => {{}} }}, children: [], isConnected: true, parentNode: null,
      focusCount: 0, scrollCount: 0,
      classList: {{
        toggle(c, f) {{ const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); }},
        add(c) {{ classes.add(c); }}, remove(c) {{ classes.delete(c); }}, contains(c) {{ return classes.has(c); }},
      }},
      setAttribute(k, v) {{ attrs[k] = String(v); }}, getAttribute(k) {{ return attrs[k] ?? null; }},
      querySelector: () => null, querySelectorAll: () => [],
      addEventListener(t, fn) {{ (listeners[t] ||= []).push(fn); }},
      async click() {{
        for (const fn of listeners.click || []) await fn({{ stopPropagation: () => {{}}, currentTarget: this }});
      }},
      focus() {{ this.focusCount += 1; }},
      scrollIntoView() {{ this.scrollCount += 1; }},
    }});
  }}
  return elements.get(id);
}}
const apiCalls = [], toasts = [], confirms = [];
const ctx = {{
  document: {{
    documentElement: {{ setAttribute: () => {{}}, getAttribute: () => null }},
    getElementById: makeEl,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {{}},
  }},
  CSS: {{ escape: (s) => String(s) }},
  encodeURIComponent, Date, Math, Map, Set, Number, Array, JSON, Boolean, Error, Promise,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: (fn) => {{ fn(); return 0; }},
  bindTextInput: () => {{}}, scheduleSave: () => {{}},
  confirm: (message) => {{ confirms.push(message); return true; }},
  __apiCalls: apiCalls, __toasts: toasts, __confirms: confirms, __getConfirmCalls: () => confirms.length, __elements: elements,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
vm.runInContext(`
  renderProjectVerificationForm = () => {{}};
  renderPostMergeForm = () => {{}};
  renderCoordinationRulesForm = () => {{}};
  renderGithubPrForm = () => {{}};
  saveNow = async () => {{}};
  refreshLiveSnapshot = async () => {{}};
  showToast = (msg, level) => __toasts.push({{ msg, level }});
  apiFetch = async (url, opts = {{}}) => {{
    __apiCalls.push({{ url, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null }});
    if (globalThis.__apiHandler) return await globalThis.__apiHandler(url, opts);
    return {{ status: "done", result: {{ outcome: "landed", message: "已合入 main" }} }};
  }};
`, ctx);
vm.runInContext({json.dumps(run_js)}, ctx);
ctx.__run().then((out) => process.stdout.write(JSON.stringify(out)));
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)



SETUP = r"""
appState.live.connected = true;
appState.live.projectId = "p1";
appState.live.projects = [{ project_id: "p1", name: "BrainSwat", integration_commit: "a".repeat(40),
  config: { git: { protected_branches: ["trunk"] }, default_verification_commands: [{ name: "t", cmd: "pytest -q" }] } }];
appState.data = {
  active_canvas_id: "c1",
  inventory: { agents: [], envs: [], projects: [{ id: "dir-p1", kind: "project", name: "BrainSwat", project_id: "p1", path: "/repo/bswat" }] },
  canvases: [{ id: "c1", name: "Main", cards: [{ entity_id: "dir-p1", kind: "project", x: 10, y: 10 }], edges: [] }],
};
const settle = async () => { for (let i = 0; i < 20; i += 1) await Promise.resolve(); };
const posts = () => __apiCalls.filter((c) => c.method === "POST").map((c) => c.url);
"""

PLANS = {
    "pull_request": {"kind": "pull_request", "available": True, "run_id": "r1", "details": {
        "host": "github.com", "repository": "o/calc", "head": "bswat/r1", "base": "main"}},
    "land": {"kind": "land", "available": True, "details": {"path": "/repo/bswat", "branch": "trunk"}},
    "write_back": {"kind": "write_back", "available": True, "details": {"path": "/home/me/<notes>"}},
    "node_export": {"kind": "node_export", "available": True, "details": {
        "node_id": "laptop", "path": "C:\\work\\calc", "is_git": False, "branch": "agent/integration"}},
}


def run(script: str, plans: dict | None = None, lang: str = "zh") -> dict:
    return _run_node(
        f"setLang({json.dumps(lang)}, {{ persist: false, rerender: false }});\n" + SETUP
        + f"globalThis.__plans = {json.dumps(plans or {})};\n" + script
    )


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class DeliverInspectorTests(unittest.TestCase):
    def test_the_tooltip_is_the_delivery_routes_sentence_with_the_real_names(self) -> None:
        expected = {
            "pull_request": ("在 GitHub 上开 PR：o/calc，bswat/r1 → main", "Open a pull request on GitHub: o/calc, bswat/r1 → main"),
            "land": ("先跑完整验收，通过后合进 /repo/bswat 的 trunk", "Run the full verification, then merge into trunk in /repo/bswat if it passes"),
            "write_back": ("把成果写回 /home/me/&lt;notes&gt;（只覆盖项目里的文件）", "Write the results back to /home/me/&lt;notes&gt; (project files only)"),
            "node_export": ("写回 laptop 上的 C:\\work\\calc（只覆盖项目里的文件）", "Write back to C:\\work\\calc on laptop (project files only)"),
        }
        opened = {**PLANS["pull_request"], "details": {**PLANS["pull_request"]["details"],
                                                       "pull_request": {"status": "OPENED", "pr_number": 7}}}
        expected["opened"] = ("把 GitHub 上的 PR #7 更新到这个批次的结果：o/calc，bswat/r1 → main",
                              "Update pull request #7 on GitHub to this run's result: o/calc, bswat/r1 → main")
        for kind, plan in {**PLANS, "opened": opened}.items():
            for lang, sentence in zip(("zh", "en"), expected[kind]):
                with self.subTest(kind=kind, lang=lang):
                    res = run("""
globalThis.__apiHandler = async (url) => (url.includes("/delivery") ? __plans.p : {});
appState.selection = { type: "card", id: "dir-p1" };
renderInspector();
await settle();
return { body: document.getElementById("inspector-body").innerHTML, box: document.getElementById("project-deliver").innerHTML,
  gets: __apiCalls.map((c) => c.url) };
""", {"p": plan}, lang)
                    self.assertIn("/api/live/projects/p1/delivery", res["gets"])
                    self.assertIn(f'<span class="deliver-tip" role="tooltip" id="project-deliver-tip">{sentence}</span>', res["box"])
                    self.assertIn('aria-describedby="project-deliver-tip"', res["box"])
                    self.assertNotIn("disabled", res["box"])
                    self.assertIn(">交付</span></button>" if lang == "zh" else ">Deliver</span></button>", res["box"])
                    for old in ("btn-land-main", "btn-export-to-node", "data-chat-pr"):
                        self.assertNotIn(old, res["body"])

    def test_a_click_confirms_the_sentence_and_calls_the_route_of_its_kind(self) -> None:
        routes = {
            "pull_request": "/api/live/runs/r1/pull-request",
            "land": "/api/live/projects/p1/integration/land-main",
            "write_back": "/api/live/projects/p1/integration/export",
            "node_export": "/api/live/projects/p1/integration/export-to-node",
        }
        for kind, plan in PLANS.items():
            with self.subTest(kind=kind):
                res = run("""
globalThis.__apiHandler = async (url, opts = {}) => {
  if (url.includes("/delivery")) return __plans.p;
  if (url.includes("/pull-request")) return { status: "OPENED", pr_number: 7, pr_url: "https://github.com/o/calc/pull/7" };
  if (url.includes("/land-main")) return { status: "done", result: { outcome: "landed", message: "landed" } };
  if (url.includes("/export-to-node")) return { diag_id: "d1" };
  if (url.includes("/diagnostics/")) return { status: "PASSED", result: { exported: { source: "directory", files: 3, deleted: 1 } } };
  if (url.endsWith("/integration/export")) return { path: "/home/me/<notes>", files: 3, deleted: 1, new_commit: "b" };
  return {};
};
appState.selection = { type: "card", id: "dir-p1" };
renderInspector();
await settle();
await document.getElementById("btn-deliver").click();
return { posts: posts(), confirms: __confirms, toasts: __toasts };
""", {"p": plan})
                self.assertEqual(res["posts"], [routes[kind]])
                self.assertEqual(len(res["confirms"]), 1)
                self.assertTrue(res["confirms"][0].startswith("交付？"))
                self.assertEqual(res["toasts"][-1]["level"], "success")

    def test_when_it_cannot_deliver_the_button_is_disabled_with_the_reason_and_a_click_changes_nothing(self) -> None:
        plans = {
            "none": {"kind": None, "available": False, "reason_code": "no_source", "reason": "x", "details": {}},
            "verify": {"kind": "land", "available": False, "reason_code": "no_verification", "reason": "x",
                       "details": {"path": "/repo/bswat", "branch": "trunk"}},
            "odd": {"kind": "node_export", "available": False, "reason_code": "node", "reason": "Node 'laptop' is not online",
                    "details": {"node_id": "laptop"}},
        }
        for name, plan in plans.items():
            with self.subTest(name=name):
                res = run("""
globalThis.__apiHandler = async (url) => (url.includes("/delivery") ? __plans.p : {});
appState.selection = { type: "card", id: "dir-p1" };
renderInspector();
await settle();
const box = document.getElementById("project-deliver").innerHTML;
const hintHidden = document.getElementById("project-land-verify-hint").classList.contains("hidden");
await document.getElementById("btn-deliver").click();
return { box, hintHidden, posts: posts(), confirms: __confirms, toasts: __toasts };
""", {"p": plan})
                self.assertRegex(res["box"], r"<button[^>]*disabled><svg[^>]*>.*?</svg><span class=\"sync-label\">交付</span></button>")
                self.assertIn('class="deliver-why muted text-xs"', res["box"])
                self.assertEqual(res["posts"], [])
                self.assertEqual(res["confirms"], [])
                self.assertEqual(res["toasts"][-1]["level"], "error")
                self.assertEqual(res["hintHidden"], name != "verify")
                want = {
                    "none": "现在不能交付：项目的代码是推送进来的，没有可以交付回去的目录或地址",
                    "verify": "现在不能交付：合入 trunk 前要跑完整验收",
                    "odd": "现在不能交付：Node 'laptop' is not online",
                }[name]
                self.assertIn(want, res["box"])

    def test_up_to_date_pr_renders_link_without_post_and_ahead_zero_stays_disabled(self) -> None:
        pr_url = "https://github.com/o/calc/pull/7"
        up_to_date = {
            **PLANS["pull_request"],
            "details": {
                **PLANS["pull_request"]["details"],
                "pull_request": {"status": "OPENED", "pr_number": 7, "pr_url": pr_url, "up_to_date": True},
            },
        }
        for lang, label, tip in (
            ("zh", "在 GitHub 上看 PR #7", "PR #7 已是这个批次的最新结果"),
            ("en", "View PR #7 on GitHub", "Pull request #7 is already up to date with this run's result"),
        ):
            with self.subTest(lang=lang):
                res = run("""
globalThis.__apiHandler = async (url) => (url.includes("/delivery") ? __plans.p : {});
appState.selection = { type: "card", id: "dir-p1" };
renderInspector();
await settle();
const box = document.getElementById("project-deliver").innerHTML;
await document.getElementById("btn-deliver").click();
return { box, posts: posts(), confirms: __confirms, toasts: __toasts };
""", {"p": up_to_date}, lang)
                self.assertIn(f'<a class="btn btn-primary btn-sm sync-btn" href="{pr_url}" target="_blank" rel="noopener noreferrer" id="btn-deliver" aria-describedby="project-deliver-tip">{label}</a>', res["box"])
                self.assertIn(f'<span class="deliver-tip" role="tooltip" id="project-deliver-tip">{tip}</span>', res["box"])
                self.assertEqual(res["posts"], [])
                self.assertEqual(res["confirms"], [])
                self.assertEqual(res["toasts"], [])

        no_url = {
            **up_to_date,
            "details": {**up_to_date["details"], "pull_request": {**up_to_date["details"]["pull_request"], "pr_url": None}},
        }
        res_no_url = run("""
globalThis.__apiHandler = async (url) => (url.includes("/delivery") ? __plans.p : {});
appState.selection = { type: "card", id: "dir-p1" };
renderInspector();
await settle();
return { box: document.getElementById("project-deliver").innerHTML };
""", {"p": no_url})
        self.assertRegex(res_no_url["box"], r"<button[^>]*disabled><svg[^>]*>.*?</svg><span class=\"sync-label\">交付</span></button>")
        self.assertIn("PR #7 已是这个批次的最新结果", res_no_url["box"])

        res_zero = run("""
globalThis.__apiHandler = async (url) => {
  if (url.includes("/delivery")) return __plans.p;
  if (url.endsWith("/sync")) return { kind: "upstream", available: false, reason_code: "up_to_date", ahead: 0, behind: 0, details: {} };
  return {};
};
appState.selection = { type: "card", id: "dir-p1" };
renderInspector();
await settle();
return { box: document.getElementById("project-deliver").innerHTML };
""", {"p": up_to_date})
        self.assertRegex(res_zero["box"], r"<button[^>]*disabled>")
        self.assertNotIn("<a ", res_zero["box"])
        self.assertIn("现在不能交付：集成分支没有目的地还没有的提交", res_zero["box"])

    def test_stale_deliver_button_reports_up_to_date_without_confirm_or_post(self) -> None:
        pr_url = "https://github.com/o/calc/pull/7"
        up_to_date = {
            **PLANS["pull_request"],
            "details": {
                **PLANS["pull_request"]["details"],
                "pull_request": {"status": "OPENED", "pr_number": 7, "pr_url": pr_url, "up_to_date": True},
            },
        }
        res = run("""
let reads = 0;
globalThis.__apiHandler = async (url) => {
  if (url.includes("/delivery")) return (reads += 1) === 1 ? __plans.initial : __plans.fresh;
  return {};
};
appState.selection = { type: "card", id: "dir-p1" };
renderInspector();
await settle();
await document.getElementById("btn-deliver").click();
return { posts: posts(), confirms: __confirms, toasts: __toasts };
""", {"initial": PLANS["pull_request"], "fresh": up_to_date})
        self.assertEqual(res["posts"], [])
        self.assertEqual(res["confirms"], [])
        self.assertEqual(res["toasts"][-1]["level"], "success")
        self.assertIn("PR #7 已是这个批次的最新结果", res["toasts"][-1]["msg"])


if __name__ == "__main__":
    unittest.main()


SYNC_PLANS = {
    "behind": {"kind": "local_git", "available": True, "behind": 3, "ahead": 2, "integration_branch": "agent/integration",
               "merge_verified": False, "details": {"path": "/repo/bswat", "branch": "trunk"}},
    "even": {"kind": "local_git", "available": False, "reason_code": "up_to_date", "reason": "x", "behind": 0, "ahead": 0,
             "integration_branch": "agent/integration", "details": {"path": "/repo/bswat", "branch": "trunk"}},
    "node": {"kind": "node_git", "available": True, "reason_code": "ask_node", "reason": "x", "behind": None, "ahead": 1,
             "integration_branch": "agent/integration", "details": {"node_id": "laptop", "path": "C:\\work\\calc"}},
}


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class SyncInspectorTests(unittest.TestCase):
    """B136: Sync ↓ beside Deliver ↑, with the counts and sentences of the Broker's sync plan."""

    def render(self, sync_plan: dict, extra: str = "", agents: list | None = None, post: dict | None = None) -> dict:
        return run("""
globalThis.__apiHandler = async (url, opts = {}) => {
  if (url.includes("/delivery")) return __plans.d;
  if (url.endsWith("/sync-agents")) return { agents: __plans.agents };
  if (url.endsWith("/sync/conflict-task")) return { task_id: "sync-1", run_id: "run-9" };
  if (url.endsWith("/sync") && (opts.method || "GET") === "POST") return __plans.post || { kind: "local_git", outcome: "merged", verified: false, integration_commit: "c".repeat(40), old_commit: "a".repeat(40) };
  if (url.endsWith("/sync")) return __plans.s;
  return {};
};
appState.selection = { type: "card", id: "dir-p1" };
renderInspector();
await settle();
const out = { sync: document.getElementById("project-sync").innerHTML, deliver: document.getElementById("project-deliver").innerHTML,
  conflict: document.getElementById("project-sync-conflict-slot").innerHTML };
""" + extra + """
return { ...out, posts: posts(), calls: __apiCalls, confirms: __confirms, toasts: __toasts };
""", {"d": PLANS["land"], "s": sync_plan, "agents": agents or [], "post": post})

    def test_counts_and_sentences_follow_the_plan(self) -> None:
        res = self.render(SYNC_PLANS["behind"])
        self.assertIn('<span class="sync-count" aria-hidden="true">3</span>', res["sync"])
        self.assertIn("把 /repo/bswat 的 trunk 上 3 个新提交带进 agent/integration</span>", res["sync"])
        self.assertNotIn("disabled", res["sync"])
        self.assertIn('<path d="M12 5v14M5 12l7 7 7-7"/>', res["sync"])  # down
        self.assertIn('<span class="sync-count" aria-hidden="true">2</span>', res["deliver"])
        self.assertIn('<path d="M12 19V5M5 12l7-7 7 7"/>', res["deliver"])  # up
        even = self.render(SYNC_PLANS["even"])
        self.assertRegex(even["sync"], r"<button[^>]*disabled>")
        self.assertIn("现在不用或不能同步：agent/integration 已经有基线的全部改动", even["sync"])
        self.assertRegex(even["deliver"], r"<button[^>]*disabled>")  # nothing the destination lacks
        self.assertIn("现在不能交付：集成分支没有目的地还没有的提交", even["deliver"])
        node = self.render(SYNC_PLANS["node"])
        self.assertNotIn("sync-count", node["sync"])  # only the node can tell: no number, still enabled
        self.assertNotRegex(node["sync"], r"<button[^>]*disabled>")
        self.assertIn("让节点 laptop 把 C:\\work\\calc 里的新提交带进 agent/integration", node["sync"])

    def test_a_project_of_several_places_is_named_by_its_places(self) -> None:
        plan = {**SYNC_PLANS["behind"], "kind": "several", "details": {}, "behind": None,
                "sources": [{"folder": "api", "changed": True}, {"folder": "web", "changed": False}]}
        res = self.render(plan, 'await document.getElementById("btn-sync").click();')
        self.assertTrue(res["confirms"][0].startswith("同步？\n\n把这些地方的新代码一起带进 agent/integration：api"), res["confirms"])
        unknown = self.render({**plan, "sources": [{"folder": "api", "changed": None}]})
        self.assertIn("把每个地方的新代码一起带进 agent/integration", unknown["sync"])
        self.assertNotRegex(res["sync"] + res["confirms"][0] + unknown["sync"], r"\{\w+\}|undefined")

    def test_a_click_confirms_the_same_sentence_and_says_an_unverified_merge_plainly(self) -> None:
        res = self.render(SYNC_PLANS["behind"], 'await document.getElementById("btn-sync").click();')
        self.assertEqual(res["posts"], ["/api/live/projects/p1/sync"])
        (confirm,) = res["confirms"]
        self.assertTrue(confirm.startswith("同步？\n\n把 /repo/bswat 的 trunk 上 3 个新提交带进 agent/integration"))
        self.assertIn("这次合并不会被验证", confirm)
        self.assertIn("没有验证", res["toasts"][-1]["msg"])

    def test_a_conflicting_sync_is_told_once_in_the_conflict_panel(self) -> None:
        conflict = {"kind": "local_git", "outcome": "conflict", "conflict_files": ["a.py"], "sync_id": "sync-abc",
                    "baseline_commit": "b" * 40, "old_commit": "a" * 40, "integration_commit": "a" * 40}
        res = self.render(SYNC_PLANS["behind"], """
await document.getElementById("btn-sync").click();
const fb = document.getElementById("project-integration-feedback");
out.feedbackShown = Boolean(fb && !fb.classList.contains("hidden") && fb.textContent);
""", post=conflict)
        self.assertEqual(res["posts"], ["/api/live/projects/p1/sync"])
        self.assertEqual(res["toasts"], [])
        self.assertFalse(res["feedbackShown"])

    def test_a_conflict_lists_the_files_and_dispatches_only_after_the_operator_confirms(self) -> None:
        plan = {**SYNC_PLANS["behind"], "open_sync": {
            "sync_id": "sync-abc", "kind": "local_git", "status": "CONFLICT", "label": "trunk of /repo/bswat",
            "baseline_commit": "b" * 40, "conflict_files": ["src/<app>.py"]}}
        click = """
document.getElementById("sel-sync-conflict-agent").value = "codex-1";
document.getElementById("sel-sync-conflict-run").value = "";
globalThis.confirm = (m) => { __confirms.push(m); return globalThis.__answer; };
globalThis.__answer = false;
await document.getElementById("btn-sync-conflict-task").click();
out.afterNo = posts().slice();
globalThis.__answer = true;
await document.getElementById("btn-sync-conflict-task").click();
"""
        res = self.render(plan, click, agents=["codex-1"])
        self.assertIn("<code>src/&lt;app&gt;.py</code>", res["conflict"])
        self.assertIn("/repo/bswat 的 trunk（bbbbbbbb）和 agent/integration 冲突", res["conflict"])  # named in zh
        self.assertIn('<option value="codex-1">codex-1</option>', res["conflict"])
        self.assertEqual(res["afterNo"], [])
        self.assertEqual(len(res["confirms"]), 2)
        self.assertIn("派一个解决冲突的任务给 codex-1", res["confirms"][1])
        self.assertIn("bbbbbbbb", res["confirms"][1])
        (post,) = [c for c in res["calls"] if c["method"] == "POST"]
        self.assertEqual(post["url"], "/api/live/projects/p1/sync/conflict-task")
        self.assertEqual((post["body"]["sync_id"], post["body"]["target_agent"]), ("sync-abc", "codex-1"))
        self.assertNotIn("run_id", post["body"])

    def test_a_conflict_task_that_ended_unaccepted_can_be_dispatched_again(self) -> None:
        open_sync = {"sync_id": "sync-abc", "kind": "local_git", "status": "CONFLICT", "label": "x", "baseline_commit": "b" * 40,
                     "conflict_files": ["a.py"], "task": {"task_id": "sync-1", "status": "FAILED_EXHAUSTED"}}
        res = self.render({**SYNC_PLANS["behind"], "open_sync": open_sync}, agents=["codex-1"])
        self.assertIn("解决冲突任务 sync-1 没有被接受就结束了（FAILED_EXHAUSTED）", res["conflict"])
        self.assertIn('id="btn-sync-conflict-task"', res["conflict"])
        running = self.render({**SYNC_PLANS["behind"], "open_sync": {**open_sync, "task": {"task_id": "sync-1", "status": "LEASED"}}})
        self.assertNotIn('id="btn-sync-conflict-task"', running["conflict"])
