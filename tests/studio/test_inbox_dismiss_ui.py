"""Tests for B66 frontend: dismissible Brain message × button in operator inbox."""

from __future__ import annotations

import json
import subprocess
import unittest
from pathlib import Path

import ma_studio
from tests.studio.test_theme_tokens import NODE_BIN

STUDIO_STATIC = Path(ma_studio.__file__).resolve().parent / "static"
JS_DIR = STUDIO_STATIC / "js"


def _run_node(script: str) -> dict:
    proc = subprocess.run([NODE_BIN, "-e", script], capture_output=True, encoding="utf-8", check=False, timeout=15)
    if proc.returncode != 0:
        raise AssertionError(f"Node script failed (rc={proc.returncode}):\n{proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


@unittest.skipUnless(NODE_BIN, "node binary required to execute Studio frontend scripts")
class InboxDismissUiTests(unittest.TestCase):
    def test_only_dismissible_brain_messages_render_dismiss_button_and_i18n(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "inbox.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id = "") {{
  const classes = new Set(), attrs = {{}};
  let html = "";
  return {{
    id, textContent: "", title: "", disabled: false, dataset: {{}},
    classList: {{
      toggle(c, f) {{ const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); }},
      add(c) {{ classes.add(c); }}, remove(c) {{ classes.delete(c); }}, contains(c) {{ return classes.has(c); }},
    }},
    setAttribute(k, v) {{ attrs[k] = String(v); }}, getAttribute(k) {{ return attrs[k] ?? null; }},
    addEventListener() {{}}, querySelectorAll() {{ return []; }},
    get innerHTML() {{ return html; }},
    set innerHTML(v) {{ html = String(v); }},
  }};
}}
const els = {{}};
const ctx = {{
  els,
  document: {{
    documentElement: makeEl("html"),
    getElementById: (id) => (els[id] ||= makeEl(id)),
    createElement: (tag) => makeEl(tag),
    addEventListener: () => {{}},
  }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);

const out = vm.runInContext(`
  appState.live.connected = true;
  appState.live.projectId = "p1";
  appState.live.projectRegistered = true;

  const items = [
    {{
      kind: "brain_message", run_id: "r1", brain_id: "brain-1", message_id: "msg-1", dismissible: true,
      text: "请确认是否继续",
      actions: [
        {{ id: "reply", method: "POST", path: "/api/live/brains/brain-1/messages", input: "text" }},
        {{ id: "dismiss", method: "POST", path: "/api/live/inbox/brain-messages/msg-1/read" }},
      ],
    }},
    {{
      kind: "review", run_id: "r1", task_id: "t1", task_title: "T1",
      actions: [{{ id: "accept", method: "POST", path: "/api/live/tasks/t1/accept" }}],
    }},
    {{
      kind: "brain_message", run_id: "r1", brain_id: "brain-1", message_id: "msg-2", dismissible: false,
      text: "不可关闭",
      actions: [{{ id: "reply", method: "POST", path: "/api/live/brains/brain-1/messages", input: "text" }}],
    }},
    {{
      kind: "brain_message", run_id: "r1", brain_id: "brain-1", dismissible: true,
      text: "缺少 message_id",
      actions: [{{ id: "reply", method: "POST", path: "/api/live/brains/brain-1/messages", input: "text" }}],
    }},
    {{
      kind: "task_stalled", run_id: "r1", task_id: "t2", task_title: "T2", dismissible: true,
      actions: [{{ id: "open_task", method: "GET", path: "/api/live/tasks/t2" }}],
    }},
  ];

  const views = items.map((it) => formatInboxItem(it));
  appState.live.inbox = {{ projectId: "p1", items, total: items.length, loaded: true, error: null }};

  setLang("zh", {{ persist: false }});
  renderInboxPane();
  const zhHtml = els["run-inbox-body"].innerHTML;

  setLang("en", {{ persist: false }});
  renderInboxPane();
  const enHtml = els["run-inbox-body"].innerHTML;

  ({{ views, zhHtml, enHtml }});
`, ctx);
process.stdout.write(JSON.stringify(out));
"""
        res = _run_node(script)
        views = res["views"]
        self.assertTrue(views[0]["dismissible"])
        self.assertEqual([a["id"] for a in views[0]["actions"]], ["reply"])
        for idx in (1, 2, 3, 4):
            self.assertFalse(views[idx]["dismissible"], f"item {idx} should not be dismissible")

        # Exactly one × button rendered (only for item 0)
        self.assertEqual(res["zhHtml"].count("data-inbox-dismiss="), 1)
        self.assertIn('data-inbox-dismiss="0"', res["zhHtml"])
        self.assertIn('data-message-id="msg-1"', res["zhHtml"])
        self.assertIn('aria-label="标记已读并关闭"', res["zhHtml"])
        self.assertIn('title="标记已读并从收件箱移除"', res["zhHtml"])
        self.assertNotIn('data-action-id="dismiss"', res["zhHtml"])

        self.assertEqual(res["enHtml"].count("data-inbox-dismiss="), 1)
        self.assertIn('aria-label="Mark as read and dismiss"', res["enHtml"])
        self.assertIn('title="Mark as read and dismiss from inbox"', res["enHtml"])

    def test_paused_executor_renders_resume_action_in_both_languages(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "inbox.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
const body = {{ innerHTML: "", querySelectorAll: () => [] }};
const calls = [];
const ctx = {{
  body, calls,
  document: {{ getElementById: (id) => id === "run-inbox-body" ? body : null, addEventListener() {{}} }},
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
ctx.apiFetch = async (path, opts) => {{ calls.push([path, opts.method]); return {{ resumed: true }}; }};
vm.runInContext(`(async () => {{
  const item = {{
    kind: "executor_paused", agent_id: "codex", node_id: "node",
    paused_reason: "CLI login required",
    actions: [{{ id: "resume", method: "POST", path: "/api/live/nodes/node/executors/codex/resume" }}],
  }};
  appState.live.connected = true;
  appState.live.projectId = "p1";
  appState.live.projectRegistered = true;
  appState.live.inbox = {{ projectId: "p1", items: [item], total: 1, loaded: true }};
  setLang("zh", {{ persist: false }});
  renderInboxPane();
  const zh = body.innerHTML;
  setLang("en", {{ persist: false }});
  renderInboxPane();
  const en = body.innerHTML;
  await executeInboxAction(item, formatInboxItem(item).actions[0]);
  return {{ zh, en, calls }};
}})()`, ctx).then((out) => process.stdout.write(JSON.stringify(out)));
"""
        res = _run_node(script)
        self.assertIn("codex 已暂停：CLI login required", res["zh"])
        self.assertIn('data-action-id="resume">恢复</button>', res["zh"])
        self.assertIn("codex paused: CLI login required", res["en"])
        self.assertIn('data-action-id="resume">Resume</button>', res["en"])
        self.assertEqual(res["calls"], [["/api/live/nodes/node/executors/codex/resume", "POST"]])

    def test_click_dismiss_optimistic_remove_and_refresh_on_success(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "inbox.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id = "") {{
  const classes = new Set(), attrs = {{}};
  let html = "";
  let dismissBtns = [];
  return {{
    id, textContent: "", title: "", disabled: false, dataset: {{}},
    classList: {{
      toggle(c, f) {{ const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); }},
      add(c) {{ classes.add(c); }}, remove(c) {{ classes.delete(c); }}, contains(c) {{ return classes.has(c); }},
    }},
    setAttribute(k, v) {{ attrs[k] = String(v); }}, getAttribute(k) {{ return attrs[k] ?? null; }},
    addEventListener() {{}},
    get innerHTML() {{ return html; }},
    set innerHTML(v) {{
      html = String(v);
      dismissBtns = [];
      const re = /data-inbox-dismiss="(\\d+)"[^>]*data-message-id="([^"]*)"/g;
      let m;
      while ((m = re.exec(html)) !== null) {{
        const listeners = {{}};
        dismissBtns.push({{
          disabled: false,
          dataset: {{ inboxDismiss: m[1], messageId: m[2] }},
          addEventListener(t, fn) {{ (listeners[t] ||= []).push(fn); }},
          click() {{ return Promise.all((listeners.click || []).map((fn) => fn({{ stopPropagation() {{}} }}))); }},
        }});
      }}
    }},
    querySelectorAll(sel) {{
      if (sel === "[data-inbox-dismiss]") return dismissBtns;
      return [];
    }},
    get _dismissBtns() {{ return dismissBtns; }},
  }};
}}
const els = {{}}, fetchCalls = [], toasts = [];
let resolveRead = null;
const ctx = {{
  els,
  finishRead: () => resolveRead && resolveRead(),
  document: {{
    documentElement: makeEl("html"),
    getElementById: (id) => (els[id] ||= makeEl(id)),
    createElement: (tag) => makeEl(tag),
    addEventListener: () => {{}},
  }},
  fetch: (url, opts = {{}}) => {{
    const u = String(url), m = (opts.method || "GET").toUpperCase();
    fetchCalls.push({{ method: m, url: u }});
    if (m === "POST" && u.includes("/api/live/inbox/brain-messages/")) {{
      return new Promise((resolve) => {{
        resolveRead = () => resolve({{ ok: true, status: 200, json: async () => ({{ message_id: "msg-42", read_count: 1 }}) }});
      }});
    }}
    if (u.startsWith("/api/live/inbox?")) {{
      return Promise.resolve({{
        ok: true, status: 200,
        json: async () => ({{
          project_id: "p1", total: 1,
          items: [{{ kind: "review", run_id: "r1", task_id: "t1", task_title: "T1", actions: [] }}],
        }}),
      }});
    }}
    return Promise.resolve({{ ok: true, status: 200, json: async () => ({{}}) }});
  }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
ctx.showToast = (msg, level) => {{ toasts.push({{ msg, level }}); }};

(async () => {{
  const res = await vm.runInContext(`(async () => {{
    appState.live.connected = true;
    appState.live.projectId = "p1";
    appState.live.projectRegistered = true;
    appState.live.inbox = {{
      projectId: "p1",
      total: 2,
      loaded: true,
      error: null,
      items: [
        {{ kind: "review", run_id: "r1", task_id: "t1", task_title: "T1", actions: [] }},
        {{
          kind: "brain_message", run_id: "r1", brain_id: "brain-1", message_id: "msg-42", dismissible: true,
          text: "请确认",
          actions: [
            {{ id: "reply", method: "POST", path: "/api/live/brains/brain-1/messages", input: "text" }},
            {{ id: "dismiss", method: "POST", path: "/api/live/inbox/brain-messages/msg-42/read" }},
          ],
        }},
      ],
    }};
    renderTopbarInboxBadge();
    renderInboxPane();

    const btn = els["run-inbox-body"]._dismissBtns[0];
    const clickPromise = btn.click();

    // Before POST resolves: item is already optimistically removed
    const inFlightItems = appState.live.inbox.items.map((it) => it.kind);
    const inFlightTotal = appState.live.inbox.total;
    const inFlightHtml = els["run-inbox-body"].innerHTML;
    const inFlightBadge = els["topbar-inbox-label"].textContent;

    finishRead();
    await clickPromise;

    return {{
      inFlightItems,
      inFlightTotal,
      inFlightHtml,
      inFlightBadge,
      finalItems: appState.live.inbox.items.map((it) => it.kind),
      finalTotal: appState.live.inbox.total,
      finalHtml: els["run-inbox-body"].innerHTML,
      finalBadge: els["topbar-inbox-label"].textContent,
    }};
  }})()`, ctx);
  process.stdout.write(JSON.stringify({{ ...res, fetchCalls, toasts }}));
}})();
"""
        res = _run_node(script)
        self.assertEqual(res["inFlightItems"], ["review"])
        self.assertEqual(res["inFlightTotal"], 1)
        self.assertNotIn("msg-42", res["inFlightHtml"])
        self.assertEqual(res["inFlightBadge"], "需要你 1")

        self.assertEqual(res["finalItems"], ["review"])
        self.assertEqual(res["finalTotal"], 1)
        self.assertNotIn("msg-42", res["finalHtml"])
        self.assertEqual(res["finalBadge"], "需要你 1")
        self.assertEqual(res["toasts"], [])
        self.assertEqual(
            [(c["method"], c["url"]) for c in res["fetchCalls"]],
            [
                ("POST", "/api/live/inbox/brain-messages/msg-42/read"),
                ("GET", "/api/live/inbox?project_id=p1"),
            ],
        )

    def test_click_dismiss_failure_restores_item_and_shows_error_toast(self) -> None:
        files = [str(JS_DIR / n) for n in ("i18n.js", "core.js", "live.js", "inbox.js")]
        script = f"""
const fs = require("fs"), vm = require("vm");
function makeEl(id = "") {{
  const classes = new Set(), attrs = {{}};
  let html = "";
  let dismissBtns = [];
  return {{
    id, textContent: "", title: "", disabled: false, dataset: {{}},
    classList: {{
      toggle(c, f) {{ const n = f === undefined ? !classes.has(c) : Boolean(f); n ? classes.add(c) : classes.delete(c); }},
      add(c) {{ classes.add(c); }}, remove(c) {{ classes.delete(c); }}, contains(c) {{ return classes.has(c); }},
    }},
    setAttribute(k, v) {{ attrs[k] = String(v); }}, getAttribute(k) {{ return attrs[k] ?? null; }},
    addEventListener() {{}},
    get innerHTML() {{ return html; }},
    set innerHTML(v) {{
      html = String(v);
      dismissBtns = [];
      const re = /data-inbox-dismiss="(\\d+)"[^>]*data-message-id="([^"]*)"/g;
      let m;
      while ((m = re.exec(html)) !== null) {{
        const listeners = {{}};
        dismissBtns.push({{
          disabled: false,
          dataset: {{ inboxDismiss: m[1], messageId: m[2] }},
          addEventListener(t, fn) {{ (listeners[t] ||= []).push(fn); }},
          click() {{ return Promise.all((listeners.click || []).map((fn) => fn({{ stopPropagation() {{}} }}))); }},
        }});
      }}
    }},
    querySelectorAll(sel) {{
      if (sel === "[data-inbox-dismiss]") return dismissBtns;
      return [];
    }},
    get _dismissBtns() {{ return dismissBtns; }},
  }};
}}
const els = {{}}, fetchCalls = [], toasts = [];
let rejectRead = null;
const ctx = {{
  els,
  failRead: () => rejectRead && rejectRead(),
  document: {{
    documentElement: makeEl("html"),
    getElementById: (id) => (els[id] ||= makeEl(id)),
    createElement: (tag) => makeEl(tag),
    addEventListener: () => {{}},
  }},
  fetch: (url, opts = {{}}) => {{
    const u = String(url), m = (opts.method || "GET").toUpperCase();
    fetchCalls.push({{ method: m, url: u }});
    if (m === "POST" && u.includes("/api/live/inbox/brain-messages/")) {{
      return new Promise((resolve) => {{
        rejectRead = () => resolve({{ ok: false, status: 500, json: async () => ({{ detail: "db locked" }}) }});
      }});
    }}
    return Promise.resolve({{ ok: true, status: 200, json: async () => ({{}}) }});
  }},
  Date, Math, Map, Set, Number, Array, JSON, URLSearchParams,
  clearInterval: () => {{}}, setInterval: () => 0, clearTimeout: () => {{}}, setTimeout: () => 0,
}};
vm.createContext(ctx);
for (const p of {json.dumps(files)}) vm.runInContext(fs.readFileSync(p, "utf8"), ctx);
ctx.showToast = (msg, level) => {{ toasts.push({{ msg, level }}); }};

(async () => {{
  const res = await vm.runInContext(`(async () => {{
    appState.live.connected = true;
    appState.live.projectId = "p1";
    appState.live.projectRegistered = true;
    appState.live.inbox = {{
      projectId: "p1",
      total: 2,
      loaded: true,
      error: null,
      items: [
        {{
          kind: "brain_message", run_id: "r1", brain_id: "brain-1", message_id: "msg-err", dismissible: true,
          text: "需要确认部署方案",
          actions: [{{ id: "reply", method: "POST", path: "/api/live/brains/brain-1/messages", input: "text" }}],
        }},
        {{ kind: "review", run_id: "r1", task_id: "t1", task_title: "T1", actions: [] }},
      ],
    }};
    renderTopbarInboxBadge();
    renderInboxPane();

    const btn = els["run-inbox-body"]._dismissBtns[0];
    const clickPromise = btn.click();

    const inFlightItems = appState.live.inbox.items.map((it) => it.kind);
    const inFlightTotal = appState.live.inbox.total;

    failRead();
    await clickPromise;

    return {{
      inFlightItems,
      inFlightTotal,
      restoredItems: appState.live.inbox.items.map((it) => it.message_id || it.task_id),
      restoredTotal: appState.live.inbox.total,
      restoredHtml: els["run-inbox-body"].innerHTML,
      restoredBadge: els["topbar-inbox-label"].textContent,
    }};
  }})()`, ctx);
  process.stdout.write(JSON.stringify({{ ...res, fetchCalls, toasts }}));
}})();
"""
        res = _run_node(script)
        self.assertEqual(res["inFlightItems"], ["review"])
        self.assertEqual(res["inFlightTotal"], 1)

        self.assertEqual(res["restoredItems"], ["msg-err", "t1"])
        self.assertEqual(res["restoredTotal"], 2)
        self.assertIn("msg-err", res["restoredHtml"])
        self.assertIn("需要确认部署方案", res["restoredHtml"])
        self.assertEqual(res["restoredBadge"], "需要你 2")
        self.assertEqual(len(res["toasts"]), 1)
        self.assertEqual(res["toasts"][0]["level"], "error")
        self.assertIn("db locked", res["toasts"][0]["msg"])
        self.assertEqual(
            [(c["method"], c["url"]) for c in res["fetchCalls"]],
            [("POST", "/api/live/inbox/brain-messages/msg-err/read")],
        )


if __name__ == "__main__":
    unittest.main()
