"""F61: copying a canvas and switching a project card, through the real canvas-setup.js functions."""

from __future__ import annotations

import json

from tests.studio.test_i18n_ui import JS_DIR, _run_node


def test_a_copied_canvas_switched_to_another_project_keeps_its_team_wired_without_new_edges() -> None:
    script = r"""
const fs = require("fs"), vm = require("vm"), assert = require("node:assert/strict");
const ctx = { Date, JSON };
const plain = (value) => JSON.parse(JSON.stringify(value));  // values from the vm realm
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(FILE, "utf8"), ctx);
const canvas = {
  id: "main", name: "Main", description: "team",
  cards: [
    { kind: "agent", entity_id: "brain", x: 1, y: 1 }, { kind: "agent", entity_id: "coder", x: 2, y: 2 },
    { kind: "project", entity_id: "dir-old", x: 3, y: 3, canvas_prompt_override: "about the old project" },
    { kind: "env", entity_id: "env-box", x: 4, y: 4 },
  ],
  edges: [
    { id: "e1", source: "brain", target: "coder", permission: "delegate" },
    { id: "e2", source: "coder", target: "dir-old", permission: "worktree-rw", direction: "bidirectional" },
    { id: "e3", source: "dir-old", target: "env-box", permission: "hosted-on" },
  ],
};
const original = JSON.stringify(canvas);
const copy = ctx.copyCanvasData(canvas, "copy", "Copy");
const switched = ctx.rebindProjectCard(copy, "dir-old", "dir-new");
assert.equal(JSON.stringify(canvas), original);
assert.deepEqual(plain(switched),
  { moved: 1, duplicates: 0, hostingDropped: 1, merged: false, noteCleared: true });
assert.deepEqual(plain(copy.cards[2]), { kind: "project", entity_id: "dir-new", x: 3, y: 3, canvas_prompt_override: "" });
assert.equal(copy.description, "team");
assert.deepEqual(plain(copy.edges.map((e) => [e.source, e.target, e.permission])),
  [["brain", "coder", "delegate"], ["coder", "dir-new", "worktree-rw"]]);
assert.ok(copy.edges.every((e) => !["e1", "e2", "e3"].includes(e.id)));

// The new project already has a card here: the two merge and an edge it already has is not added twice.
copy.cards.push({ kind: "project", entity_id: "dir-third", x: 5, y: 5 });
copy.edges.push({ id: "e4", source: "coder", target: "dir-third", permission: "worktree-rw", direction: "bidirectional" });
copy.edges.push({ id: "e5", source: "brain", target: "dir-new", permission: "read-only" });
const merged = ctx.rebindProjectCard(copy, "dir-new", "dir-third");
assert.deepEqual(plain(merged),
  { moved: 1, duplicates: 1, hostingDropped: 0, merged: true, noteCleared: false });
assert.deepEqual(plain(copy.cards.map((c) => c.entity_id)), ["brain", "coder", "env-box", "dir-third"]);
assert.deepEqual(plain(copy.edges.map((e) => [e.source, e.target])),
  [["brain", "coder"], ["coder", "dir-third"], ["brain", "dir-third"]]);
process.stdout.write('{"ok":true}');
""".replace("FILE", json.dumps(str(JS_DIR / "canvas-setup.js")))
    assert _run_node(script) == {"ok": True}
