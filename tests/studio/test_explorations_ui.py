"""F69: explorations are marked wherever Studio lists a task, and the drawer and dispatch window act on them."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio
from test_chat_quota_ui import NODE_BIN

JS_DIR = Path(ma_studio.__file__).resolve().parent / "static" / "js"
FILES = (
    "i18n.js", "core.js", "live.js", "task-status.js", "live-task.js", "cards.js", "inspector-diff.js",
    "task-drawer.js", "dag.js", "run-mode.js", "inbox.js", "chat.js", "dispatch-modal.js",
)

HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const els = {}, calls = [], asked = [];
function makeEl(id = "") {
  const classes = new Set(), listeners = {}, own = new Map();
  return {
    id, value: "", textContent: "", placeholder: "", checked: false, open: false, dataset: {}, children: [], _html: "",
    classList: {
      add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c),
      toggle: (c, f) => { (f === undefined ? !classes.has(c) : f) ? classes.add(c) : classes.delete(c); },
    },
    setAttribute() {}, getAttribute: () => null, focus() {}, contains: () => false, closest: () => null,
    addEventListener(kind, fn) { (listeners[kind] ||= []).push(fn); },
    click() { return Promise.all((listeners.click || []).map((fn) => fn({ currentTarget: this, target: this }))); },
    get innerHTML() { return this._html; },
    set innerHTML(v) {
      this._html = String(v); own.clear();
      for (const m of this._html.matchAll(/ id="([^"]+)"/g)) { own.set(m[1], els[m[1]] = makeEl(m[1])); }
    },
    querySelector: (sel) => sel.startsWith("#") ? own.get(sel.slice(1)) || null : null, querySelectorAll: () => [],
    insertAdjacentHTML() {}, append() {},
  };
}
const ctx = {
  document: {
    activeElement: null, getElementById: (id) => (els[id] ||= makeEl(id)), querySelector: () => null,
    querySelectorAll: () => [], addEventListener() {}, documentElement: makeEl(),
  },
  window: { addEventListener() {} }, CSS: { escape: String }, URLSearchParams, els, calls, asked,
  confirm: (text) => { asked.push(text); return true; },
  clearInterval() {}, setInterval: () => 0, clearTimeout() {}, setTimeout: () => 0,
};
vm.createContext(ctx);
for (const file of FILES) vm.runInContext(fs.readFileSync(file, "utf8"), ctx);
vm.runInContext(`
  showToast = () => {}; saveNow = async () => {}; refreshLiveSnapshot = async () => {}; loadLiveTaskDetail = () => {};
  renderAll = () => renderTaskDrawer({ force: true });
  apiFetch = async (url, opts = {}) => {
    calls.push({ url, body: opts.body ? JSON.parse(opts.body) : null });
    return { ok: true, task: { task_id: "t-new" } };
  };
  appState.data = {
    active_canvas_id: "c1", canvases: [{ id: "c1", name: "Main", cards: [{ entity_id: "ex-1", kind: "agent" }], edges: [] }],
    inventory: { agents: [{ id: "ex-1", kind: "agent", name: "Executor" }], projects: [], envs: [] },
  };
  appState.live.connected = true; appState.live.projectId = "p1";
  appState.live.projects = [{ project_id: "p1", config: { default_verification_commands: [{ name: "t", cmd: "pytest -q", required: true }] } }];
  appState.live.workers = [{ agent_id: "ex-1", executor_type: "mock", health: "READY", node_id: "n1" }];
  const task = (id, status, extra = {}) => ({ task_id: id, title: "Idea " + id, task_type: "IMPLEMENT", status,
    target_agent: "ex-1", worktree_branch: "agent/p1/" + id + "/ex-1-a1", ...extra });
  appState.live.mappedRuns = normalizeBrokerRuns({ project_id: "p1", runs: [{
    run_id: "r1", title: "Run", goal: "G", status: "COMPLETED", owner_brain_id: "planner", tasks: [
      task("kept", "ACCEPTED", { explore: true, branch_deleted: false }),
      task("gone", "ACCEPTED", { explore: true, branch_deleted: true }),
      task("open", "IN_REVIEW", { explore: true, branch_deleted: false }),
      task("plain", "ACCEPTED"),
    ],
  }] });
  getCanvasRuns = () => appState.live.mappedRuns;
  findRunAndTask = (runId, taskId) => {
    const run = appState.live.mappedRuns.find((r) => r.id === runId);
    return { run, task: run.tasks.find((tk) => tk.id === taskId) };
  };
  const drawer = (id) => {
    appState.live.selectedTaskDetail = { taskId: id, fp: id, data: {
      task: { task_id: id, project_id: "p1", spec: { scope: { paths: ["src/app.py"] }, verification: { commands: [] } } },
      attempts: [], events: [], logs: [] } };
    openTaskDrawer("r1", id);
    return document.getElementById("task-drawer-content").innerHTML;
  };
`, ctx);
vm.runInContext(`(async () => { ${BODY} })()`, ctx).then((out) => process.stdout.write(JSON.stringify(out)));
"""


@unittest.skipUnless(NODE_BIN, "needs Node.js")
class ExplorationUiTests(unittest.TestCase):
    def run_js(self, body: str):
        files = json.dumps([str(JS_DIR / name) for name in FILES])
        proc = subprocess.run(
            [NODE_BIN], input=f"const FILES = {files}, BODY = {json.dumps(body)};\n{HARNESS}",
            capture_output=True, encoding="utf-8", timeout=15, check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_every_task_list_marks_explorations_and_chat_never_calls_them_merged(self) -> None:
        out = self.run_js("""
          const e = { task_id: "e", title: "Idea", target_agent: "ex-1", explore: true }, p = { ...e, explore: undefined };
          const inbox = (explore) => {
            appState.live.projectRegistered = true;
            appState.live.inbox = { loaded: true, total: 1, items: [{ kind: "review", task_id: "e", task_title: "Idea", explore,
              actions: [{ id: "accept", method: "POST", path: "/x" }] }] };
            renderInboxPane();
            return document.getElementById("run-inbox-body").innerHTML;
          };
          const status = (id) => taskStatusLine(findRunAndTask("r1", id).task).text;
          return {
            chat: [chatTaskLinesHtml([e], "r1", null), chatTaskLinesHtml([p], "r1", null)], inbox: [inbox(true), inbox(undefined)],
            drawer: [drawer("open"), drawer("plain")],
            accepted: [status("kept"), status("gone"), status("plain")],
            card: chatCardHtml({ kind: "explored", seq: 1, run_id: "r1", tasks: [e] }, {}),
            counts: chatRunCountsText(chatRunSummary("r1", {}, { cards: [] }).counts),
          };
        """)
        for place in ("chat", "inbox", "drawer"):
            with self.subTest(place=place):
                marked, plain = out[place]
                self.assertIn("pill-explore", marked)
                self.assertNotIn("pill-explore", plain)
        self.assertIn("接受探索（不合入）", out["inbox"][0])
        self.assertIn("接受探索（不合入）", out["drawer"][0])
        self.assertIn("分支保留着", out["accepted"][0])
        self.assertIn("分支已删除", out["accepted"][1])
        self.assertIn("已合入", out["accepted"][2])
        self.assertIn("没有合入", out["card"])
        self.assertEqual(out["counts"], "已合入 1/4 · 2 个探索")
        dag, runs = ((JS_DIR / name).read_text(encoding="utf-8") for name in ("dag.js", "run-mode.js"))
        self.assertIn("${explorePillHtml(tk)}", dag)
        self.assertIn("${explorePillHtml(tk)}", runs)

    def test_accepted_exploration_drawer_deletes_the_branch_and_continues_from_it(self) -> None:
        out = self.run_js("""
          const gone = drawer("gone"), open = drawer("open"), kept = drawer("kept");
          await els["btn-drawer-explore-delete"].click();
          const deleted = calls.splice(0);
          drawer("kept");
          await els["btn-drawer-explore-continue"].click();
          const prefilled = { shown: !els["dm-base-from"].classList.contains("hidden"), text: els["dm-base-from"].textContent,
            scope: els["dm-scope-paths"].value, brainHidden: els["dm-choice-brain"].classList.contains("hidden") };
          els["dm-prompt"].value = "Finish the idea";
          await submitDispatchModal();
          const sent = calls.splice(0);
          openDispatchModal({ preselectedAgentId: "ex-1" });  // the next dispatch must not inherit the base
          els["dm-prompt"].value = "Something else";
          await submitDispatchModal();
          return { gone, open, kept, asked, deleted, prefilled, sent, next: calls };
        """)
        self.assertIn("agent/p1/kept/ex-1-a1", out["kept"])
        for button in ("btn-drawer-explore-delete", "btn-drawer-explore-continue"):
            self.assertIn(button, out["kept"])
            self.assertNotIn(button, out["gone"])
            self.assertNotIn(button, out["open"])
        self.assertEqual(len(out["asked"]), 1)
        self.assertEqual([c["url"] for c in out["deleted"]], ["/api/live/tasks/kept/exploration-branch/delete"])
        self.assertTrue(out["prefilled"]["shown"] and out["prefilled"]["brainHidden"])
        self.assertIn("kept", out["prefilled"]["text"])
        self.assertEqual(out["prefilled"]["scope"], "src/app.py")
        (sent,) = out["sent"]
        self.assertEqual((sent["url"], sent["body"]["base_from_task"]), ("/api/live/runs/r1/tasks", "kept"))
        self.assertNotIn("explore", sent["body"])
        self.assertNotIn("base_from_task", out["next"][-1]["body"])

    def test_dispatch_checkbox_sends_explore_only_for_code_changing_tasks(self) -> None:
        out = self.run_js("""
          const send = async (type, sandbox, checked) => {
            openDispatchModal({ preselectedAgentId: "ex-1" });
            const reset = els["dm-explore"].checked;
            els["dm-prompt"].value = "Try an idea";
            els["dm-task-type"].value = type; els["dm-sandbox"].value = sandbox; els["dm-explore"].checked = checked;
            syncDispatchReviewFields();
            const hidden = els["dm-explore-wrap"].classList.contains("hidden");
            await submitDispatchModal();
            return [reset, hidden, calls.at(-1).body.explore ?? null];
          };
          return [await send("IMPLEMENT", "workspace-write", true), await send("IMPLEMENT", "workspace-write", false),
                  await send("REVIEW", "read-only", true), await send("IMPLEMENT", "read-only", true)];
        """)
        self.assertEqual(out, [[False, False, True], [False, False, None], [False, True, None], [False, True, None]])


if __name__ == "__main__":
    unittest.main()
