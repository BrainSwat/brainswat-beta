"""Node-based unit tests for F30/F31 Studio coordination UI."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import ma_studio

STUDIO_JS = Path(ma_studio.__file__).resolve().parent / "static" / "js"


def _find_modern_node() -> str | None:
    candidates: list[str] = []
    which_node = shutil.which("node")
    if which_node:
        candidates.append(which_node)
    try:
        import playwright  # type: ignore[import-not-found]

        bundled = Path(playwright.__file__).resolve().parent / "driver" / ("node.exe" if sys.platform == "win32" else "node")
        if bundled.exists():
            candidates.append(str(bundled))
    except Exception:
        pass

    for path in candidates:
        try:
            proc = subprocess.run([path, "-v"], capture_output=True, text=True, check=False, timeout=5)
            m = re.match(r"v(\d+)\.", (proc.stdout or "").strip())
            if proc.returncode == 0 and m and int(m.group(1)) >= 16:
                return path
        except Exception:
            continue
    return None


NODE_BIN = _find_modern_node()


def _run_node(files: list[str], body: str) -> dict:
    loads = "\n".join(f'vm.runInContext(fs.readFileSync({json.dumps(str(STUDIO_JS / f))}, "utf8"), ctx);' for f in files)
    script = f"""
const fs = require("fs");
const vm = require("vm");
function makeCtx(extra = {{}}) {{
  const ctx = {{
    document: {{ getElementById: () => null, querySelector: () => null, addEventListener: () => {{}} }},
    encodeURIComponent, Map, Set, Date, Array, JSON, Promise, Error,
    setTimeout: () => 0, clearTimeout: () => {{}}, ...extra,
  }};
  vm.createContext(ctx);
  {loads}
  return ctx;
}}
(async () => {{ {body} }})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class CoordinationUiTests(unittest.TestCase):
    def test_coordination_rules_render_and_save_request_bodies(self) -> None:
        res = _run_node(
            ["i18n.js", "core.js", "live.js", "deliver.js", "baseline-sync.js", "prompt-editor.js", "inspector-cards.js"],
            """
const calls = [], toasts = [];
let failNext = false;
const ctx = makeCtx();
ctx.showToast = (msg, kind) => toasts.push({ msg, kind });
ctx.refreshLiveSnapshot = async () => {};
ctx.apiFetch = async (url, opts) => {
  calls.push({ url, method: opts.method, body: JSON.parse(opts.body) });
  if (failNext) throw new Error("invalid glob pattern");
  return { ok: true };
};
vm.runInContext(`
  appState.live.connected = true;
  appState.live.mergeChecks = new Map([["p1", { scope_overlap_policy: "reject", cross_review: { paths: ["src/ma_broker/**"] } }]]);
`, ctx);
const handlers = {}, fields = { disabled: false, hidden: false }, errorEl = { textContent: "" };
let hoursValue = "8";
const policyEl = { value: "reject" }, pathsEl = { value: "src/ma_broker/**" };
const form = {
  dataset: { projectId: "p1" }, isConnected: false, parentElement: null,
  elements: { namedItem: (n) => ({ scope_overlap_policy: policyEl, cross_review_paths: pathsEl, max_run_hours: { value: hoursValue } }[n] || null) },
  querySelector: (s) => ({ ".coordination-unavailable": { textContent: "" }, ".coordination-fields": fields, ".coordination-error": errorEl }[s] || null),
  addEventListener: (ev, fn) => { handlers[ev] = fn; },
};
const slot = { innerHTML: "", firstElementChild: form, append: () => {} };
ctx.renderCoordinationRulesForm(slot, "p1");
const initialHtml = slot.innerHTML;
policyEl.value = "queue";
pathsEl.value = "  src/ma_broker/** \\n\\n studio/static/** \\n";
await handlers.submit({ preventDefault: () => {} });
pathsEl.value = "   \\n  ";
await handlers.submit({ preventDefault: () => {} });
failNext = true;
await handlers.submit({ preventDefault: () => {} });
const failedErrorText = errorEl.textContent;
failNext = false;
hoursValue = "12";
await handlers.submit({ preventDefault: () => {} });
process.stdout.write(JSON.stringify({ initialHtml, calls, toasts, failedErrorText, errorText: errorEl.textContent }));
""",
        )
        self.assertIn("协作规则", res["initialHtml"])
        self.assertIn('value="reject" selected', res["initialHtml"])
        self.assertIn("src/ma_broker/**", res["initialHtml"])
        self.assertIn("改动命中这些路径的任务，合入前要由另一个执行者完成只读审查；留空关闭", res["initialHtml"])
        self.assertEqual(
            res["calls"][:4],
            [
                {"url": "/api/live/projects/p1/scope-overlap-policy", "method": "PUT", "body": {"policy": "queue"}},
                {"url": "/api/live/projects/p1/cross-review", "method": "PUT", "body": {"paths": ["src/ma_broker/**", "studio/static/**"]}},
                {"url": "/api/live/projects/p1/scope-overlap-policy", "method": "PUT", "body": {"policy": "queue"}},
                {"url": "/api/live/projects/p1/cross-review", "method": "PUT", "body": {"paths": []}},
            ],
        )
        # The run time limit is written only when it changed.
        self.assertEqual([c for c in res["calls"] if "run-duration" in c["url"]], [res["calls"][-1]])
        self.assertEqual(res["calls"][-1]["body"], {"seconds": 43200})
        self.assertEqual(res["failedErrorText"], "invalid glob pattern")
        self.assertEqual(res["errorText"], "")
        self.assertTrue(any(t["kind"] == "success" for t in res["toasts"]))
        self.assertTrue(any(t["kind"] == "error" and "invalid glob pattern" in t["msg"] for t in res["toasts"]))

    def test_coordination_rules_task_timeout_and_protected_paths_ui(self) -> None:
        res = _run_node(
            ["i18n.js", "core.js", "live.js", "deliver.js", "baseline-sync.js", "prompt-editor.js", "inspector-cards.js"],
            """
const calls = [], toasts = [];
let failProtected = false;
const ctx = makeCtx();
ctx.showToast = (msg, kind) => toasts.push({ msg, kind });
ctx.refreshLiveSnapshot = async () => {};
ctx.apiFetch = async (url, opts) => {
  const body = JSON.parse(opts.body);
  calls.push({ url, method: opts.method, body });
  if (failProtected && url.endsWith("/protected-paths")) throw new Error("invalid protected path");
  return { ok: true };
};
vm.runInContext(`
  appState.live.connected = true;
  appState.live.projects = [{ project_id: "p1", config: { guardrails: {
    max_run_duration_sec: 28800, default_task_timeout_sec: 90, protected_paths: ["docs/ROADMAP.md"],
  } } }];
  appState.live.mergeChecks = new Map([["p1", { scope_overlap_policy: "queue", cross_review: null }]]);
`, ctx);
const handlers = {}, fields = { disabled: false, hidden: false }, errorEl = { textContent: "" };
const policyEl = { value: "queue" }, pathsEl = { value: "" }, hoursEl = { value: "8" };
const timeoutEl = { value: "1.5" }, protectedEl = { value: "docs/ROADMAP.md" };
const form = {
  dataset: { projectId: "p1" }, isConnected: false, parentElement: null,
  elements: { namedItem: (n) => ({
    scope_overlap_policy: policyEl, cross_review_paths: pathsEl, max_run_hours: hoursEl,
    default_task_timeout_min: timeoutEl, protected_paths: protectedEl,
  }[n] || null) },
  querySelector: (s) => ({ ".coordination-unavailable": { textContent: "" }, ".coordination-fields": fields, ".coordination-error": errorEl }[s] || null),
  addEventListener: (ev, fn) => { handlers[ev] = fn; },
};
const slot = { innerHTML: "", firstElementChild: form, append: () => {} };
ctx.renderCoordinationRulesForm(slot, "p1");
const initialHtml = slot.innerHTML;

// Submit without touching timeout (90s = 1.5m) or protected paths: neither new endpoint is called.
policyEl.value = "reject";
await handlers.submit({ preventDefault: () => {} });
const callsAfterOtherSave = calls.slice();

// Edit only protected paths: only /protected-paths is called.
protectedEl.value = "  docs/** \\n\\n config.toml \\n";
await handlers.submit({ preventDefault: () => {} });
const callsAfterProtected = calls.slice(callsAfterOtherSave.length);

// Out-of-range timeout: rejected with error, input preserved, no new requests.
timeoutEl.value = "200";
const beforeBadTimeout = calls.length;
await handlers.submit({ preventDefault: () => {} });
const badTimeoutError = errorEl.textContent;
const badTimeoutKept = timeoutEl.value;
const badTimeoutCallCount = calls.length - beforeBadTimeout;

// Valid timeout change: only /default-task-timeout is called.
timeoutEl.value = "45";
const beforeGoodTimeout = calls.length;
await handlers.submit({ preventDefault: () => {} });
const callsAfterTimeout = calls.slice(beforeGoodTimeout);

// Server 400 on /protected-paths: error shown and cleared input preserved.
protectedEl.value = "";
failProtected = true;
await handlers.submit({ preventDefault: () => {} });
const serverErrText = errorEl.textContent;
const serverErrKept = protectedEl.value;
failProtected = false;
await handlers.submit({ preventDefault: () => {} });
const clearedCall = calls[calls.length - 1];

// Re-render after snapshot reflects saved values.
vm.runInContext(`
  appState.live.projects[0].config.guardrails.default_task_timeout_sec = 2700;
  appState.live.projects[0].config.guardrails.protected_paths = [];
`, ctx);
ctx.renderCoordinationRulesForm(slot, "p1");
const reopenedHtml = slot.innerHTML;

process.stdout.write(JSON.stringify({
  initialHtml, reopenedHtml, callsAfterOtherSave, callsAfterProtected,
  badTimeoutError, badTimeoutKept, badTimeoutCallCount, callsAfterTimeout,
  serverErrText, serverErrKept, clearedCall,
}));
""",
        )
        self.assertIn('name="default_task_timeout_min"', res["initialHtml"])
        self.assertIn('step="any"', res["initialHtml"])
        self.assertIn('value="1.5"', res["initialHtml"])
        self.assertIn("docs/ROADMAP.md", res["initialHtml"])
        self.assertNotIn("护栏", res["initialHtml"])

        self.assertEqual(
            [c["url"] for c in res["callsAfterOtherSave"]],
            ["/api/live/projects/p1/scope-overlap-policy", "/api/live/projects/p1/cross-review"],
        )
        self.assertEqual(
            [c for c in res["callsAfterProtected"] if "protected-paths" in c["url"] or "default-task-timeout" in c["url"]],
            [{"url": "/api/live/projects/p1/protected-paths", "method": "PUT", "body": {"paths": ["docs/**", "config.toml"]}}],
        )
        self.assertIn("1", res["badTimeoutError"])
        self.assertIn("120", res["badTimeoutError"])
        self.assertEqual(res["badTimeoutKept"], "200")
        self.assertEqual(res["badTimeoutCallCount"], 0)
        self.assertEqual(
            [c for c in res["callsAfterTimeout"] if "protected-paths" in c["url"] or "default-task-timeout" in c["url"]],
            [{"url": "/api/live/projects/p1/default-task-timeout", "method": "PUT", "body": {"seconds": 2700}}],
        )
        self.assertEqual(res["serverErrText"], "invalid protected path")
        self.assertEqual(res["serverErrKept"], "")
        self.assertEqual(res["clearedCall"], {"url": "/api/live/projects/p1/protected-paths", "method": "PUT", "body": {"paths": []}})
        self.assertIn('value="45"', res["reopenedHtml"])
        self.assertNotIn("docs/ROADMAP.md", res["reopenedHtml"])

    def test_the_pr_card_says_where_pull_requests_go_and_asks_for_no_repository_or_token_a_login_covers(self) -> None:
        """F67: a project created from a GitHub address has its repository in that address and a token from the
        host's order, so the card names both and can be switched on as it is; another host gets no form at all."""
        res = _run_node(
            ["i18n.js", "core.js", "live.js", "project-upstream.js", "deliver.js", "baseline-sync.js", "prompt-editor.js", "inspector-cards.js"],
            """
const calls = [];
const login = { integration: "github", state: "connected", account: "octo" };
const target = { available: true, reason: "", from_upstream: true, host: "github.com", repository: "team/shop", base: "trunk" };
const answer = { github_pr: { enabled: true, auto: false, repository: null, token_ref_configured: false }, target,
  credential: { host: "github.com", set: true, source: "integration", login } };
const ctx = makeCtx();
ctx.showToast = () => {};
ctx.refreshLiveSnapshot = async () => {};
ctx.apiFetch = async (url, opts = {}) => { calls.push({ url, method: opts.method || "GET", body: opts.body ? JSON.parse(opts.body) : null }); return answer; };
vm.runInContext(`
  appState.live.connected = true;
  appState.live.projects = [{ project_id: "p1", config: { github_pr: null } }];
`, ctx);
const html = (view, lang) => { vm.runInContext(`setLang(${JSON.stringify(lang || "zh")})`, ctx); return ctx.githubPrFormHtml("p1", view.github_pr, view, ""); };
const out = {
  login: html(answer), loginEn: html(answer, "en"),
  none: html({ ...answer, credential: { host: "github.com", set: false, login: { ...login, state: "not_connected" } } }),
  reconnect: html({ ...answer, credential: { host: "github.com", set: false, login: { ...login, state: "needs_reconnect" } } }),
  stored: html({ ...answer, credential: { host: "github.com", set: true, source: "operator" } }),
  plain: html({ github_pr: { enabled: false }, target: { ...target, from_upstream: false, repository: "" }, credential: null }),
  other: html({ github_pr: { enabled: false }, target: { available: false, reason: "other_host", from_upstream: true, host: "git.example.test" }, credential: null }),
  local: html({ github_pr: { enabled: false }, target: { available: false, reason: "local_upstream", from_upstream: true, host: "" }, credential: null }),
};
// Switching it on with nothing typed: allowed because the Broker said a login covers the host.
const handlers = {}, errorEl = { textContent: "" };
const fields = { enabled: { checked: true }, auto: { checked: false }, token_ref: { value: "" } };
const form = {
  dataset: { projectId: "p1" }, isConnected: false, parentElement: null,
  elements: { namedItem: (n) => fields[n] || null },
  querySelector: (s) => (s === ".post-merge-error" ? errorEl : null),
  addEventListener: (ev, fn) => { handlers[ev] = fn; },
};
const slot = { innerHTML: "", firstElementChild: form, append: () => {} };
ctx.renderGithubPrForm(slot, "p1");
await new Promise((r) => setImmediate(r));
await handlers.submit({ preventDefault: () => {} });
process.stdout.write(JSON.stringify({ ...out, calls, error: errorEl.textContent }));
""",
        )
        self.assertIn("PR 开到 github.com 上的 team/shop，目标分支 trunk", res["login"])
        self.assertIn("用 GitHub 登录（octo）开 PR。", res["login"])
        self.assertNotIn('name="repository"', res["login"])
        self.assertIn("留空：用上面说的那个", res["login"])
        self.assertIn("Pull requests go to team/shop on github.com, against trunk", res["loginEn"])
        self.assertIn("Opened with the GitHub login as octo.", res["loginEn"])
        self.assertIn("在「集成」里连接 GitHub，为 github.com 保存令牌，或在下面填令牌位置", res["none"])
        self.assertIn("GitHub 登录（octo）需要到「集成」里重新连接", res["reconnect"])
        self.assertIn("用为 github.com 保存的令牌开 PR。", res["stored"])
        self.assertIn('name="repository"', res["plain"])  # F45 as before: the repository is the operator's to name
        self.assertNotIn("PR 开到", res["plain"])
        self.assertIn("这个项目的代码来自 git.example.test。PR 只能开在 GitHub 上", res["other"])
        self.assertIn("没有可以开 PR 的地方", res["local"])
        for name in ("other", "local"):
            self.assertIn("disabled hidden", res[name])
        self.assertNotIn("disabled hidden", res["login"])
        self.assertEqual(res["error"], "")
        self.assertEqual(res["calls"], [
            {"url": "/api/live/projects/p1/github-pr", "method": "GET", "body": None},
            {"url": "/api/live/projects/p1/github-pr", "method": "PUT", "body": {"enabled": True, "auto": False}},
        ])

    def test_github_pr_settings_send_a_token_location_never_a_token(self) -> None:
        """F45: the form refuses what is not env:/file: before it leaves the browser, and a blank location keeps the
        stored one."""
        res = _run_node(
            ["i18n.js", "core.js", "live.js", "deliver.js", "baseline-sync.js", "prompt-editor.js", "inspector-cards.js"],
            """
const calls = [];
const ctx = makeCtx();
ctx.showToast = () => {};
ctx.refreshLiveSnapshot = async () => {};
ctx.apiFetch = async (url, opts) => { calls.push({ url, method: opts.method, body: JSON.parse(opts.body) }); return {}; };
vm.runInContext(`
  appState.live.connected = true;
  appState.live.projects = [{ project_id: "p1", config: { github_pr: { enabled: false, token_ref_configured: false } } }];
`, ctx);
const handlers = {}, errorEl = { textContent: "" };
const fields = { enabled: { checked: true }, auto: { checked: false }, repository: { value: " o/calc " }, token_ref: { value: "" } };
const form = {
  dataset: { projectId: "p1" }, isConnected: false, parentElement: null,
  elements: { namedItem: (n) => fields[n] || null },
  querySelector: (s) => (s === ".post-merge-error" ? errorEl : null),
  addEventListener: (ev, fn) => { handlers[ev] = fn; },
};
const slot = { innerHTML: "", firstElementChild: form, append: () => {} };
ctx.renderGithubPrForm(slot, "p1");
const errors = [];
const submit = async () => { errorEl.textContent = ""; await handlers.submit({ preventDefault: () => {} }); errors.push(errorEl.textContent); };
await submit();
fields.token_ref.value = "ghp_0123456789abcdef";
await submit();
fields.token_ref.value = "env:GH_TOKEN";
fields.repository.value = "https://github.com/o/calc";
await submit();
fields.repository.value = " o/calc ";
await submit();
vm.runInContext(`appState.live.projects[0].config.github_pr.token_ref_configured = true;`, ctx);
fields.token_ref.value = "";
await submit();
ctx.renderGithubPrForm(slot, "p1");
process.stdout.write(JSON.stringify({ calls, errors, keptHint: slot.innerHTML.includes("已设置；留空保持不变") }));
""",
        )
        self.assertEqual(res["errors"][:3], [
            "开启前先填令牌位置", "令牌位置只能是 env:变量名 或 file:文件路径，不能是令牌本身", "仓库要写成 owner/repo",
        ])
        body = {"enabled": True, "auto": False, "repository": "o/calc"}
        self.assertEqual(res["calls"], [
            {"url": "/api/live/projects/p1/github-pr", "method": "PUT", "body": {**body, "token_ref": "env:GH_TOKEN"}},
            {"url": "/api/live/projects/p1/github-pr", "method": "PUT", "body": body},
        ])
        self.assertTrue(res["keptHint"])

    def test_cross_run_overlap_toast_only_for_same_run_false(self) -> None:
        res = _run_node(
            ["i18n.js", "core.js", "dispatch-modal.js"],
            """
const toasts = [];
let rejectMode = false;
const els = {
  "dm-prompt": { value: "Implement feature\\nDo work" },
  "dm-task-type": { value: "IMPLEMENT" },
  "dm-sandbox": { value: "workspace-write" },
  "dm-depends-on": { value: "" },
  "dm-scope-paths": { value: "" },
  "dm-timeout-min": { value: "" },
  "dm-timeout-error": { textContent: "" },
  "dm-verify-list": { children: [] },
  "dm-verify-error": { textContent: "" },
  "dm-error": { textContent: "", classList: { toggle() {} } },
  "btn-submit-dispatch": { disabled: false },
};
const ctx = makeCtx({
  document: { getElementById: (id) => els[id] || null, querySelector: () => null, addEventListener: () => {} },
});
ctx.collectVerificationCommands = () => ({ commands: [{ name: "test", cmd: "pytest", required: true }], error: "" });
ctx.closeDispatchModal = () => {};
ctx.refreshLiveSnapshot = async () => {};
ctx.renderAll = () => {};
ctx.showToast = (msg, kind) => toasts.push({ msg, kind });
ctx.apiFetch = async () => {
  if (rejectMode) throw new Error("scope overlaps with run-other");
  return {
    task: { task_id: "t-new" },
    dag: {
      scope_overlaps: [
        { task_id: "t-new", other_task_id: "t-same", other_run_id: "r1", other_run_owner: "brain-a", same_run: true },
        { task_id: "t-new", other_task_id: "t-other", other_run_id: "r2", other_run_owner: "brain-b", same_run: false },
      ],
    },
  };
};
vm.runInContext('_dispatchState.targetRun = { id: "r1" }; _dispatchState.assigneeType = "agent"; _dispatchState.selectedAgentId = "agent-a"; _dispatchState.mode = "dispatch"; _dispatchState.submitting = false;', ctx);
await ctx.submitDispatchModal();
rejectMode = true;
vm.runInContext('_dispatchState.targetRun = { id: "r1" }; _dispatchState.submitting = false;', ctx);
await ctx.submitDispatchModal();
process.stdout.write(JSON.stringify({ toasts }));
""",
        )
        toasts = res["toasts"]
        self.assertEqual(
            [t for t in toasts if t["kind"] == "warn"],
            [{"msg": "与批次 r2（负责：brain-b）的任务 t-other 改动范围重叠，将排队等待", "kind": "warn"}],
        )
        self.assertFalse(any("t-same" in t["msg"] for t in toasts))
        self.assertTrue(any(t["kind"] == "error" and "scope overlaps with run-other" in t["msg"] for t in toasts))

    def test_needs_cross_review_confirm_resends_and_cancel_stops(self) -> None:
        res = _run_node(
            ["i18n.js", "core.js", "live.js"],
            """
async function runScenario(confirmAnswer) {
  const calls = [], toasts = [], confirms = [];
  const ctx = makeCtx({ confirm: (msg) => { confirms.push(msg); return confirmAnswer; } });
  vm.runInContext('appState.live.projectId = "p1";', ctx);
  ctx.getActiveCanvas = () => ({ id: "c1" });
  ctx.refreshLiveSnapshot = async () => {};
  ctx.showToast = (msg, kind) => toasts.push({ msg, kind });
  ctx.apiFetch = async (url, opts) => {
    const body = JSON.parse(opts.body);
    calls.push({ url, body });
    if (!body.skip_cross_review) {
      return { merged: false, status: "NEEDS_CROSS_REVIEW", reasons: ["Changed files src/ma_broker/a.py hit cross-review paths"] };
    }
    return { merged: true, status: "MERGED" };
  };
  await ctx.runLiveTaskAction("t-1", "accept");
  return { calls, toasts, confirms };
}
process.stdout.write(JSON.stringify({ confirmed: await runScenario(true), cancelled: await runScenario(false) }));
""",
        )
        confirmed = res["confirmed"]
        self.assertEqual(len(confirmed["calls"]), 2)
        self.assertNotIn("skip_cross_review", confirmed["calls"][0]["body"])
        self.assertIs(confirmed["calls"][1]["body"]["skip_cross_review"], True)
        self.assertIn("这个任务的改动命中交叉审查路径，还没有通过的审查：", confirmed["confirms"][0])
        self.assertIn("Changed files src/ma_broker/a.py hit cross-review paths", confirmed["confirms"][0])
        self.assertIn("仍要跳过交叉审查直接合入？（会记入事件）", confirmed["confirms"][0])
        self.assertTrue(any("已验收合并" in t["msg"] for t in confirmed["toasts"]))
        self.assertFalse(any("合并冲突" in t["msg"] for t in confirmed["toasts"]))

        cancelled = res["cancelled"]
        self.assertEqual(len(cancelled["calls"]), 1)
        self.assertEqual([t["msg"] for t in cancelled["toasts"]], ["已保留待审查"])
        self.assertFalse(any("合并冲突" in t["msg"] for t in cancelled["toasts"]))


if __name__ == "__main__":
    unittest.main()
