"""The list of projects on no canvas or archived, and the delete confirmation, through the real scripts in Node."""

from __future__ import annotations

import json
import unittest

from tests.studio.test_i18n_ui import JS_DIR, NODE_BIN, _run_node

FILES = [str(JS_DIR / name) for name in ("i18n.js", "core.js", "project-dialog.js", "canvas-setup.js", "project-shelf.js")]

# "placed" is on the canvas, "loose" on none, "old" archived and on none, "kept" archived and still on the canvas.
STATE = r"""
const entity = (id) => ({ id: "dir-" + id, kind: "project", name: id, project_id: id });
const indexed = (id, name, archived) => ({ project_id: id, name, archived_at: archived ? "2026-12-01T00:00:00Z" : null, config: { git: {} } });
appState.data = {
  active_canvas_id: "main", inventory: { agents: [], projects: [entity("placed"), entity("kept")], envs: [] },
  canvases: [{ id: "main", name: "Main", cards: [{ kind: "project", entity_id: "dir-placed" }, { kind: "project", entity_id: "dir-kept" }], edges: [] }],
  _computed: { revision: 3, project_canvases: {} },
};
appState.live.connected = true;
appState.live.projectIndex = [indexed("placed", "Placed"), indexed("loose", "Loose <b>"), indexed("old", "Old", true), indexed("kept", "Kept", true)];
"""


def run_studio(body: str) -> None:
    _run_node(r"""
const fs = require("fs"), vm = require("vm"), assert = require("node:assert/strict");
const elements = {};
const el = (id) => (elements[id] ||= {
  id, dataset: {}, innerHTML: "", value: "", disabled: false, listeners: {},
  classList: { set: new Set(), add(c) { this.set.add(c); }, remove(c) { this.set.delete(c); }, contains(c) { return this.set.has(c); },
    toggle(c, on) { on ? this.set.add(c) : this.set.delete(c); }, replace(a, b) { this.set.delete(a); this.set.add(b); } },
  addEventListener(type, fn) { this.listeners[type] = fn; }, setAttribute() {}, appendChild() {}, remove() {},
});
const calls = [], toasts = [], replies = [], modals = [];
const ctx = {
  assert, calls, toasts, replies, modals, el,
  window: { matchMedia: () => ({ matches: false }) },
  document: { getElementById: el, addEventListener() {}, querySelectorAll: () => [], createElement: () => el("x" + Math.random()), body: { appendChild() {} }, visibilityState: "visible" },
  localStorage: { getItem: () => null, setItem() {} }, navigator: { language: "zh-CN" },
  setTimeout: () => 0, clearTimeout() {}, setInterval: () => 0, clearInterval() {}, URLSearchParams,
  fetch: async (url, options = {}) => {
    calls.push({ url, method: options.method || "GET", body: options.body ? JSON.parse(options.body) : null });
    const reply = replies.shift() || { status: 200, body: {} };
    return { ok: reply.status < 400, status: reply.status, json: async () => reply.body };
  },
};
vm.createContext(ctx);
for (const file of FILES) vm.runInContext(fs.readFileSync(file, "utf8"), ctx, { filename: file });
vm.runInContext(`renderAll = () => {}; refreshLiveSnapshot = async () => null; showToast = (message, kind) => toasts.push([message, kind]);
  openCanvasSetupModal = (modal) => modals.push(modal); plain = (value) => JSON.parse(JSON.stringify(value));`, ctx);
vm.runInContext("(async () => {" + STATE + BODY + "\n})()", ctx).then(() => process.stdout.write("{}")).catch((err) => { console.error(err); process.exit(1); });
""".replace("FILES", json.dumps(FILES)).replace("STATE", json.dumps(STATE)).replace("BODY", json.dumps(body)))


@unittest.skipUnless(NODE_BIN, "needs Node 16+")
class ProjectShelfUiTests(unittest.TestCase):
    def test_the_list_holds_projects_on_no_canvas_and_archived_ones_and_is_absent_without_any(self) -> None:
        run_studio("""
assert.deepEqual(plain(shelfProjects().map((e) => [e.project.project_id, e.unplaced, e.archived, e.onActiveCanvas])), [
  ["loose", true, false, false], ["old", true, true, false], ["kept", false, true, true],
]);
renderProjectShelf();
const html = el("project-shelf").innerHTML;
assert.ok(!el("project-shelf").classList.contains("hidden"));
assert.ok(html.includes("Loose &lt;b&gt;") && !html.includes("<b>"), "names are escaped");
assert.ok(html.includes('data-shelf-place="loose"') && html.includes("不在任何画布上"));
assert.ok(!html.includes('data-shelf-place="kept"'), "a project already on this canvas is not offered again");
assert.ok(!html.includes('data-shelf-project="placed"'));
// A card removed here counts at once, before any save; one put back leaves the list again.
appState.data.canvases[0].cards.shift();
assert.deepEqual(plain(shelfProjects().map((e) => e.project.project_id)), ["placed", "loose", "old", "kept"]);
appState.live.projectIndex = appState.live.projectIndex.filter((p) => p.project_id === "placed");
appState.data.canvases[0].cards.unshift({ kind: "project", entity_id: "dir-placed" });
renderProjectShelf();
assert.equal(el("project-shelf").innerHTML, "");
assert.ok(el("project-shelf").classList.contains("hidden"));
""")

    def test_delete_is_offered_only_for_an_archived_project_and_says_why_otherwise(self) -> None:
        run_studio("""
const button = (id) => projectDeleteButtonAttrs(appState.live.projectIndex.find((p) => p.project_id === id));
assert.equal(button("loose"), 'data-project-delete="loose" disabled title="先归档，才能删除"');
assert.equal(button("old"), 'data-project-delete="old"');
// The project dialog offers the same button next to archive, under the same rule.
appState.live.projects = [];
const dialog = (id) => projectStatusHtml({ project_id: id });
assert.ok(dialog("old").includes('id="btn-delete-project"') && !/btn-delete-project[^>]*disabled/.test(dialog("old")));
assert.ok(/btn-delete-project[^>]*disabled title="先归档，才能删除"/.test(dialog("loose")));
const row = shelfItemHtml(shelfProjects().find((e) => e.project.project_id === "loose"));
assert.ok(row.includes('<div class="shelf-note">先归档，才能删除</div>'));
assert.ok(row.includes('data-shelf-archive="loose" data-archived="true"'));
const archived = shelfItemHtml(shelfProjects().find((e) => e.project.project_id === "old"));
assert.ok(!archived.includes("shelf-note") && archived.includes('data-archived="false"'));
assert.ok(/data-shelf-place="old" disabled/.test(archived), "an archived project is unarchived before it is placed");
""")

    def test_the_confirmation_shows_what_the_broker_counted_and_deletes_with_the_id_in_the_body(self) -> None:
        run_studio("""
const preview = {
  project_id: "old", name: "Old", archived: true, can_delete: true, blockers: [],
  counts: { runs: 3, tasks: 7, conversations: 2, messages: 9 },
  repository: { path: "/data/repos/old.git", exists: true, size_bytes: 2048 },
  canvases: [{ id: "main", name: "Main <i>" }], brains: [{ brain_id: "b1", name: "Planner" }],
};
replies.push({ status: 200, body: preview });
await openDeleteProjectModal("old");
assert.equal(calls[0].url, "/api/live/projects/old/deletion");
const modal = modals[0];
assert.ok(modal.bodyHtml.includes("3 个批次、7 个任务、2 个对话（9 条消息）"));
assert.ok(modal.bodyHtml.includes("/data/repos/old.git（2.0 KB）"));
assert.ok(modal.bodyHtml.includes("Main &lt;i&gt;") && modal.bodyHtml.includes("Planner"));
assert.ok(modal.bodyHtml.includes("各 Worker 节点上这个项目的镜像仓库和工作目录"));
assert.ok(el("btn-confirm-canvas-setup").disabled, "nothing is deleted before the ID is typed");
el("inp-delete-project-id").value = "old";
el("inp-delete-project-id").listeners.input();
assert.ok(!el("btn-confirm-canvas-setup").disabled);
replies.push({ status: 200, body: { deleted: true, project_id: "old", name: "Old", leftovers: [{ path: "/data/clones/old", error: "busy" }] } });
replies.push({ status: 200, body: { active_canvas_id: "main", inventory: { agents: [], projects: [], envs: [] }, canvases: appState.data.canvases, _computed: { revision: 4 } } });
await modal.onConfirm();
assert.deepEqual(plain(calls[1]), { url: "/api/live/projects/old/delete", method: "POST", body: { project_id: "old" } });
assert.equal(appState.data._computed.revision, 4);
assert.ok(!appState.live.projectIndex.some((p) => p.project_id === "old"));
assert.deepEqual(plain(toasts), [["已永久删除项目「Old」；但这些目录没能删掉，请手动删除：/data/clones/old", "warn"]]);

// What stops a deletion is shown in the dialog, and the ID field stays closed.
const blocked = projectDeletionPreviewHtml({ ...preview, can_delete: false, blockers: [{ code: "unfinished_runs", runs: ["run-1"], message: "x" }, { code: "later_code", message: "Something new" }] });
assert.ok(blocked.includes("还有未结束的批次：run-1") && blocked.includes("Something new"));
replies.push({ status: 409, body: { detail: { code: "deletion_blocked", message: "no", blockers: [{ code: "not_archived" }] } } });
await assert.rejects(modal.onConfirm(), /没有删除：项目还没有归档/);
""")
